"""Prepare and install explicit Reach zone visibility and audibility builds."""
from dataclasses import dataclass, replace
from pathlib import Path
import struct

from . import scenario_skies, scenario_zone_sets as zones, scenario_zone_visibility as visibility
from .scenario_ai import block, value
from .scenario_resources import _copy_field, _copy_struct, _fingerprint, _references
from .scenario_save_history import current, read_bytes, revision
from .scenario_volumes import fingerprint


INPUTS = ('structure bsps', 'structure designs', 'structure seams', 'local structure seams',
          'designer zones', 'skies', 'object names', 'machines', 'machine palette')


@dataclass(frozen=True)
class Build:
    baseline: str
    inputs: tuple[str, ...]
    dependencies: tuple[tuple[str, str | None], ...]
    zones: tuple[zones.Zone, ...]
    data: bytes = b''


def stamp(path, *, disk_only=False):
    scope = current()
    path = path.resolve()
    if not disk_only and scope is not None and path in scope.reads:
        return revision(scope.reads[path])
    try:
        return fingerprint(path)
    except FileNotFoundError:
        return None


def inputs(document):
    root = document.tag.root()
    return tuple(_fingerprint(root.field(name)).hex() for name in INPUTS)


def restoring(path, api):
    scope = current()
    if scope is None or path not in scope.reads:
        return False

    def caches(tag):
        root = tag.root()
        return (_fingerprint(root.field(visibility.PVS)), _fingerprint(root.field(visibility.AUDIO)),
                tuple((value(row, 'pvs index'), value(row, 'audibility index'), _fingerprint(row.field(visibility.FOG)))
                      for row in block(root, zones.BLOCK)))

    return caches(api.TagFile.read(path)) != caches(api.TagFile.read_from_bytes(read_bytes(path)))


def dependencies(document, sky_tags=()):
    root = document.tag.root()
    refs = {ref.RelativePathWithExtension for ref, _ in _references(document, existing_only=False)}
    refs.update(sky_tags)
    for name, field in (('structure bsps', 'structure bsp'), ('structure designs', 'structure design')):
        refs.update(ref.RelativePathWithExtension for row in block(root, name) if (ref := document.reference(row, field)))
    refs.update(ref.RelativePathWithExtension for field in ('structure seams', 'local structure seams')
                if (ref := document.reference(root, field)))
    return tuple((name, stamp(document.tags_root / name)) for name in sorted(refs, key=str.casefold))


def checkpoint(document, build, *, disk_dependencies=False):
    if stamp(document.system_path) != build.baseline:
        raise ValueError('The saved scenario changed during or after the build. Build visibility and audibility again.')
    for name, expected in build.dependencies:
        if stamp(document.tags_root / name, disk_only=disk_dependencies) != expected:
            raise ValueError(f'{Path(name).name} changed since the build. Build visibility and audibility again.')


def prepare(document, edit, target, *, sky_edit=None):
    from . import scenario_lighting_resource_merge as lighting, scenario_resource_layout as resources

    baseline = revision(read_bytes(document.system_path))
    saved = zones.stage(document, edit, allow_unbuilt=True, defer_sources=True)
    catalog = saved.catalog if saved else zones.catalog(document)
    picks = tuple((i, replace(row, template='')) for i, row in enumerate(catalog.sets)
                  if row.bsps and (not target or row.uid == target))
    if not picks:
        raise ValueError('Choose a zone set with at least one structure BSP.')
    root = document.tag.root()
    sky_links = []
    palette = sky_edit.after if sky_edit else scenario_skies.read(document)
    sky_tags = {name for sky in palette.skies for name in (sky.scenery, sky.texture) if name}
    checked_dependencies = dependencies(document, sky_tags)
    if sky_edit is not None:
        source_stamps = {(document.tags_root / name).resolve(): expected for name, expected in checked_dependencies}
        for address, group, name in resources.references(document):
            if group == lighting.SKY_GROUP:
                path = resources.dependency_path(document.tags_root, name)
                linked, data = resources.read_tag(document, path, group)
                if revision(data) != source_stamps.get(path.resolve()):
                    raise ValueError(f'{path.name} changed while preparing the sky palette. Build again.')
                if not lighting.matches(document, root, linked.root(), group):
                    raise ValueError('Merge the differing sky resource before building visibility from the edited palette.')
                sky_links.append(address)
        scenario_skies.stage(document, sky_edit)
    build = Build(baseline, inputs(document), checked_dependencies, tuple(row for _, row in picks))
    scope = current()
    if scope is not None:
        for name, expected in build.dependencies:
            path = (document.tags_root / name).resolve()
            if path in scope.reads and stamp(path, disk_only=True) != expected:
                raise ValueError(f'Save the restored {path.name} before rebuilding visibility and audibility.')
    # Only the disposable build copy drops these links. Otherwise Sapien can
    # load the saved split palette over the authored skies it is meant to build.
    for i, j, field in sky_links:
        resource = document.block(root, resources.RESOURCES)[i]
        document.block(resource, resources.SPLIT)[j].field(field).set(None)
    block(root, visibility.PVS).clear()
    block(root, visibility.AUDIO).clear()
    for row in block(root, zones.BLOCK):
        row.field('pvs index').set(-1)
        row.field('audibility index').set(-1)
        block(row, visibility.FOG).clear()
    return build, picks


def pack(document, build, generated):
    """Keep only serializable cache blocks. Never store live tag pointers."""
    from ..game.sapien_objective_tree import Layout

    schema = document.definitions / document.definitions_profile / 'scenario.json'
    tag = document.api.TagFile.new(schema)
    root, layout = tag.root(), Layout()
    pvs_rows = block(root, visibility.PVS)
    audio_rows = block(root, visibility.AUDIO)
    set_rows = block(root, zones.BLOCK)
    all_bsps = 0
    for row in build.zones:
        all_bsps |= row.bsps
    checksums = visibility.compiled_checksums(document, all_bsps)
    seen = {}
    for entry, (mask, pvs, fog, audio) in zip(build.zones, generated, strict=True):
        if (mask != entry.bsps or struct.unpack_from('<Ih', pvs.raw) != (mask, 11)
                or len(pvs.children[('structure bsp pvs',)]) != mask.bit_count() or audio is None):
            raise ValueError(f'{entry.name}: Sapien did not finish building visibility and audibility.')
        visibility.verify_checksums(mask, tuple(int.from_bytes(row.raw, 'little') for row in pvs.children[('bsp checksums',)]), checksums)
        if mask not in seen:
            seen[mask] = pvs_rows.add()
            visibility.fill(pvs_rows[seen[mask]], pvs, layout)
        audio_index = audio_rows.add()
        visibility.fill(audio_rows[audio_index], audio, layout)
        zone = set_rows[set_rows.add()]
        zone.field('pvs index').set(seen[mask])
        zone.field('audibility index').set(audio_index)
        target = block(zone, visibility.FOG)
        for node in fog:
            visibility.fill(target[target.add()], node, layout)
    return replace(build, data=tag.write_to_bytes())


def audio_slot(zone_rows, audio_rows, index):
    used = [value(row, 'audibility index') for row in zone_rows]
    if 0 <= index < len(audio_rows) and used.count(index) == 1:
        return index
    reusable = next((i for i in range(len(audio_rows)) if i not in used), None)
    return audio_rows.add() if reusable is None else reusable


def generated_zones(document, build, catalog):
    """Validate the staged output against the same authoring inputs for review and save."""
    checkpoint(document, build)
    if inputs(document) != build.inputs:
        raise ValueError('The structure, sky, designer-zone or door placements differ from the build. Rebuild visibility and audibility from the current edits.')
    current_zones = zones.catalog(document, catalog)
    identities = {row.uid: (i, row) for i, row in enumerate(current_zones.sets)}
    tag = document.api.TagFile.read_from_bytes(build.data)
    source = tag.root()
    stored_zones = block(source, zones.BLOCK)
    source_pvs = block(source, visibility.PVS)
    source_audio = block(source, visibility.AUDIO)
    for expected, stored in zip(build.zones, stored_zones, strict=True):
        i, row = identities.get(expected.uid, (-1, None))
        if row != expected:
            raise ValueError(f'{expected.name}: the zone definition changed. Build visibility and audibility again.')
        pvs_index = value(stored, 'pvs index')
        audio_index = value(stored, 'audibility index')
        if not 0 <= pvs_index < len(source_pvs) or not 0 <= audio_index < len(source_audio):
            raise ValueError(f'{row.name}: saved draft is missing visibility or audibility data.')
        native_pvs = source_pvs[pvs_index]
        if row.bsps != value(native_pvs, 'structure bsp mask') & 0xffffffff or value(native_pvs, 'version') != 11:
            raise ValueError(f'{row.name}: saved draft has invalid visibility data.')
        yield i, row, native_pvs, source_audio[audio_index], stored.field(visibility.FOG)


def preview_sky(document, build, zone_edit, sky_edit, index):
    saved_zones = zones.stage(document, zone_edit, allow_unbuilt=True, defer_sources=True)
    scenario_skies.stage(document, sky_edit)
    palette = scenario_skies.read(document)
    if not 0 <= index < len(palette.skies):
        raise ValueError('Select a sky slot in the palette used for this build.')
    root = document.tag.root()
    existing_pvs = block(root, visibility.PVS)
    catalog = saved_zones.catalog if saved_zones else zones.catalog(document)
    rebuilt = {row.uid for row in build.zones}
    shared_by_slot = {}
    for user, native in zip(catalog.sets, block(root, zones.BLOCK), strict=True):
        slot = value(native, 'pvs index')
        if slot >= 0 and user.uid not in rebuilt:
            shared_by_slot.setdefault(slot, []).append(user.name)
    result = []
    for _, zone, region, _, _ in generated_zones(document, build, catalog):
        members = [bsp.path for slot, bsp in enumerate(palette.bsps) if zone.bsps & (1 << slot)]
        matches = []
        for path, data in zip(members, block(region, scenario_skies.BSP_PVS), strict=True):
            attached, visible = (tuple(i for i, row in enumerate(block(data, name)) if value(row, 'sky index') == index)
                                 for name in scenario_skies.SKY_INDICES)
            if attached or visible:
                matches.append((path, attached, visible))
        slot = visibility.matching_pvs_slot(existing_pvs, zone.bsps)
        result.append((zone, matches, shared_by_slot.get(slot, ())))
    return result


def stage(document, build, catalog=None):
    if build is None:
        return 0
    root = document.tag.root()
    target_zones = block(root, zones.BLOCK)
    target_pvs = block(root, visibility.PVS)
    target_audio = block(root, visibility.AUDIO)
    seen = {}
    for i, row, native_pvs, native_audio, fog in generated_zones(document, build, catalog):
        target = target_zones[i]
        if row.bsps not in seen:
            seen[row.bsps] = visibility.pvs_slot(target_pvs, row.bsps, zone_rows=target_zones)
            _copy_struct(native_pvs, target_pvs[seen[row.bsps]])
        target.field('pvs index').set(seen[row.bsps])
        _copy_field(fog, target.field(visibility.FOG))
        index = audio_slot(target_zones, target_audio, value(target, 'audibility index'))
        _copy_struct(native_audio, target_audio[index])
        target.field('audibility index').set(index)
    return len(build.zones)
