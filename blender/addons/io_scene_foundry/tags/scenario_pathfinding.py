"""Stage generated Reach navigation and validate it against the saved inputs."""
from collections import defaultdict, deque
from dataclasses import dataclass
from hashlib import sha256
from types import SimpleNamespace

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value
from .scenario_navigation import check_revision, revision
from .scenario_resources import _copy_field, _copy_struct, _fingerprint, _references
from .scenario_save_history import current, read_bytes
from .scenario_volumes import fingerprint


PATH_DATA = 'ai pathfinding data'
AREA_RUNTIME = ('runtime relative mean point', 'runtime reference frame', 'structure index',
                'runtime standard deviation', 'cluster occupancy')
POINT_RUNTIME = ('cluster index', 'bsp index', 'sector index')
INPUTS = (
    'structure bsps', 'structure designs', 'structure seams', 'local structure seams',
    'scenario resources', 'reference frames', 'zones', PATH_DATA, 'ai user hint data',
    'object names', 'device groups', 'machines', 'machine palette', 'scenery', 'scenery palette',
    'crates', 'crate palette', 'vehicles', 'vehicle palette',
)


@dataclass(frozen=True)
class Build:
    stamp: str
    inputs: tuple[str, ...]
    dependencies: tuple[tuple[str, str | None], ...]
    data: bytes
    count: int
    unresolved: int
    area: tuple[int, int] | None = None
    jump_links: int = 0
    bsp_mask: int = 0
    covered_areas: tuple[tuple[int, int], ...] = ()
    requested_bsp_mask: int = 0
    all_bsps: bool = False
    rail_links: int | None = None


def inputs(document, *, scoped=False):
    root = document.tag.root()
    fingerprints = tuple(_fingerprint(root.field(name)).hex() for name in INPUTS)
    if not scoped:
        return fingerprints
    from . import scenario_zone_sets
    return (*fingerprints, _fingerprint(root.field('designer zones')).hex(), scenario_zone_sets.catalog(document).revision)


def dependencies(document):
    root = document.tag.root()
    refs = {ref.RelativePathWithExtension for ref, _ in _references(document, existing_only=False)}
    refs.update(ref.RelativePathWithExtension for ref in (
        document.reference(root, 'structure seams'), document.reference(root, 'local structure seams')) if ref)
    for name, fields in (('structure bsps', ('structure bsp', 'local structure bsp')),
                         ('structure designs', ('structure design',))):
        refs.update(ref.RelativePathWithExtension for row in block(root, name) for field in fields
                    if (ref := document.reference(row, field)))
    return tuple((name, file_revision((document.tags_root / name).resolve()))
                 for name in sorted(refs, key=str.casefold))


def file_revision(path):
    try:
        return fingerprint(path)
    except FileNotFoundError:
        return None


def checkpoint(root, checks):
    for name, expected in checks:
        if file_revision((root / name).resolve()) != expected:
            raise ValueError(f'{name} changed since navigation was generated. Rebuild again.')


def restoring(document):
    scope = current()
    source = document.system_path
    if scope is None or source not in scope.reads:
        return False
    disk = document.api.TagFile.read(source).root()
    restored = document.tag.root()
    return any(_fingerprint(restored.field(name)) != _fingerprint(disk.field(name)) for name in (PATH_DATA, 'zones'))


def matching_rows(before, generated, names):
    if len(before) != len(generated):
        raise ValueError('Reach changed the number of AI navigation records. The generated data cannot be merged.')
    for index, (original, rebuilt) in enumerate(zip(before, generated)):
        for name in names:
            if _fingerprint(original.field(name)) != _fingerprint(rebuilt.field(name)):
                raise ValueError(f'Reach changed {name} in AI navigation row {index}. The generated data cannot be merged.')
        yield original, rebuilt


def copy_fields(original, rebuilt, names):
    for name in names:
        _copy_field(rebuilt.field(name), original.field(name))


def point_identity(point):
    normal = value(point, 'normal')
    return (tuple(value(point, 'position (local)').to_array()), value(point, 'area'),
            value(point, 'reference frame'), value(point, 'facing'), normal.yaw, normal.pitch,
            point.field('flags').get_flag('automatically generated'))


def matching_points(before, generated):
    # Tool can sort firing points even within one area. Keep authored row order.
    if len(before) != len(generated):
        raise ValueError('Reach changed the firing-point count. The generated data cannot be merged.')
    by_identity = defaultdict(deque)
    for point in generated:
        by_identity[point_identity(point)].append(point)
    for index, point in enumerate(before):
        matches = by_identity[point_identity(point)]
        if not matches:
            raise ValueError(f'Reach changed firing point {index}. The generated data cannot be merged.')
        yield point, matches.popleft()


def file_stamp(path):
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def bsp_stamps(document, tags_root):
    paths = set()
    for row in block(document.tag.root(), 'structure bsps'):
        for name in ('structure bsp', 'local structure bsp'):
            reference = document.reference(row, name)
            if reference is not None:
                paths.add(tags_root / reference.RelativePathWithExtension)
    return tuple((path, file_stamp(path)) for path in sorted(paths))


def check_bsps(stamps):
    for path, stamp in stamps:
        if file_stamp(path) != stamp:
            raise ValueError(f'{path.name} changed during navigation rebuild. Run the rebuild again.')


def in_scope(bsp, mask):
    return bsp >= 0 and bool(mask & (1 << bsp))


def bsp_masks(document):
    rows = block(document.tag.root(), 'structure bsps')
    enabled = sum(1 << i for i, row in enumerate(rows) if not row.field('flags').get_flag('no pathfinding'))
    return (1 << len(rows)) - 1, enabled


def binding_bsp(row):
    bsp = value(row, 'bsp index')
    return bsp if bsp >= 0 else value(row, 'structure bsp')


def check_scoped_graph(document, original, generated, mask, *, all_bsps=False):
    from .scenario_structure_inspection import dependency_path

    structures = block(document.tag.root(), 'structure bsps')
    if mask >> len(structures):
        raise ValueError('The generated navigation includes an unknown BSP.')
    if all_bsps and mask != bsp_masks(document)[1]:
        raise ValueError('The full navigation build does not cover every eligible BSP.')
    for i, row in enumerate(generated):
        rebuilt = in_scope(i, mask)
        if rebuilt or (all_bsps and i >= len(original)):
            bsp = structures[i]
            for name in ('local structure bsp', 'structure bsp'):
                if ref := document.reference(bsp, name):
                    path = dependency_path(document.tags_root, ref.RelativePathWithExtension)
                    if path.is_file():
                        compiled = document.api.TagFile.read(path).root()
                        break
            else:
                raise ValueError(f'The source tag for BSP {i} is missing.')
            checksum = value(row, 'structure checksum')
            if checksum == value(compiled, 'import info checksum'):
                continue
            # A full native rebuild fills missing No Pathfinding slots with empty rows.
            if (not rebuilt and checksum == 0
                    and not any(len(field.as_block()) for field in row.fields() if field.type_name == 'block')):
                continue
            raise ValueError(f'Generated navigation does not match the collision geometry for BSP {i}.')
        elif i < len(original):
            # A neighbouring BSP can still consume links in a skipped graph.
            if any(_fingerprint(row.field(name)) != _fingerprint(original[i].field(name))
                   for name in ('structure checksum', 'links', 'seams', 'jump seams')):
                raise ValueError(f'The build changed links in inactive BSP {i}. Check the BSPs on that seam.')
        else:
            raise ValueError(f'Inactive BSP {i} has no saved navigation row. Rebuild all BSPs first.')


def merge_generated(document, generated, mask=0, *, all_bsps=False):
    original, rebuilt = document.tag.root(), generated.tag.root()
    path_data = block(rebuilt, PATH_DATA)
    sectors = sum(len(block(row, 'sectors')) for i, row in enumerate(path_data) if not mask or in_scope(i, mask))
    if len(path_data) != len(block(original, 'structure bsps')) or not sectors:
        raise ValueError('Reach did not generate usable pathfinding for the selected BSPs.')
    if mask:
        existing = block(original, PATH_DATA)
        check_scoped_graph(document, existing, path_data, mask, all_bsps=all_bsps)
        for i, row in enumerate(path_data):
            if in_scope(i, mask) or (all_bsps and i >= len(existing)):
                while i >= len(existing):
                    existing.add()
                _copy_struct(row, existing[i])
    else:
        copy_fields(original, rebuilt, (PATH_DATA,))
    unbound = 0
    affected = set()
    scoped = mask and not all_bsps
    zones = matching_rows(block(original, 'zones'), block(rebuilt, 'zones'), ('name',))
    for zi, (zone, new_zone) in enumerate(zones):
        if scoped:
            flags = (value(zone, 'runtime bsp flags') & ~mask) | (value(new_zone, 'runtime bsp flags') & mask)
            zone.field('runtime bsp flags').set(flags)
        else:
            copy_fields(zone, new_zone, ('runtime bsp flags',))
        areas = matching_rows(block(zone, 'areas'), block(new_zone, 'areas'), ('name', 'points'))
        for ai, (area, new_area) in enumerate(areas):
            if scoped and not in_scope(value(area, 'bsp index'), mask):
                continue
            affected.add((zi, ai))
            copy_fields(area, new_area, AREA_RUNTIME)
            area.field('area flags').set_flag(
                'invalid sector def', new_area.field('area flags').get_flag('invalid sector def'))
        for point, new_point in matching_points(block(zone, 'firing positions'), block(new_zone, 'firing positions')):
            if scoped:
                bsp = binding_bsp(point)
                if not in_scope(bsp if bsp >= 0 else binding_bsp(new_point), mask):
                    continue
                affected.add((zi, value(point, 'area')))
            if mask:
                destination, sector = value(new_point, 'bsp index'), value(new_point, 'sector index')
                if sector >= 0 and (not 0 <= destination < len(path_data)
                                    or sector >= len(block(block(original, PATH_DATA)[destination], 'sectors'))):
                    raise ValueError(f'Reach returned an invalid firing point sector for AI zone {zi}.')
            copy_fields(point, new_point, POINT_RUNTIME)
            if point.field('flags').get_flag('ground point') and value(point, 'area') >= 0:
                unbound += value(point, 'bsp index') < 0 or value(point, 'sector index') < 0
    invalidate_task_connectivity(original, affected if scoped else None)
    return sectors, unbound


def invalidate_task_connectivity(root, areas=None):
    # These links depend on the generated sectors. Reach resolves them on map load.
    for objective in block(root, 'ai objectives'):
        for task in block(objective, 'tasks'):
            links = block(task, 'areas')
            if areas is None or any((value(link, 'zone'), value(link, 'area')) in areas for link in links):
                task.field('runtime flags').set_flag('area connectivity valid', False)
                for link in links:
                    for index in range(4):
                        link.field(f'connection flags {index}').set(0)


def apply_attachments(document, generated, key):
    root, built = document.tag.root(), generated.tag.root()
    current = block(root, 'zones')[key[0]]
    rebuilt = block(built, 'zones')[key[0]]
    copy_fields(current, rebuilt, ('runtime bsp flags',))
    area = block(current, 'areas')[key[1]]
    new_area = block(rebuilt, 'areas')[key[1]]
    copy_fields(area, new_area, AREA_RUNTIME)
    points, new_points = (tuple(point for point in block(zone, 'firing positions') if value(point, 'area') == key[1])
                          for zone in (current, rebuilt))
    for point, new in matching_points(points, new_points):
        copy_fields(point, new, (*POINT_RUNTIME, 'structure bsp'))
    invalidate_task_connectivity(root, {key})


def pack(document, *, full):
    schema = document.definitions / document.definitions_profile / 'scenario.json'
    generated = document.api.TagFile.new(schema)
    copy_fields(generated.root(), document.tag.root(), ('zones', PATH_DATA) if full else ('zones',))
    return generated.write_to_bytes()


def link_counts(document, bsp_mask):
    jump_links = rail_links = 0
    for i, bsp in enumerate(block(document.tag.root(), PATH_DATA)):
        if not bsp_mask or in_scope(i, bsp_mask):
            for hint in block(bsp, 'pathfinding hints'):
                kind = value(hint, 'hint type')
                jump_links += kind in ('jump link', 'vault link')
                rail_links += kind == 'rail link'
    return jump_links, rail_links


def stage(document, build):
    if build is None:
        return False
    if (sha256(read_bytes(document.system_path)).hexdigest() != build.stamp
            or inputs(document, scoped=bool(build.bsp_mask)) != build.inputs):
        raise ValueError('Navigation inputs changed. Discard the build, save input edits, and rebuild again.')
    checkpoint(document.tags_root, build.dependencies)
    generated = SimpleNamespace(tag=document.api.TagFile.read_from_bytes(build.data))
    if build.area is None:
        sectors, unresolved = merge_generated(document, generated, build.bsp_mask, all_bsps=build.all_bsps)
        if (sectors, unresolved) != (build.count, build.unresolved):
            raise ValueError('The staged navigation data is incomplete. Rebuild again.')
        if build.rail_links is not None and link_counts(document, build.bsp_mask) != (build.jump_links, build.rail_links):
            raise ValueError('The staged navigation links changed. Rebuild AI Navigation again.')
    else:
        apply_attachments(document, generated, build.area)
    return True


def prepare(path, tags_root, expected_revision, scratch, generate, *, bsp_mask=0, all_bsps=False, zone_edit=None):
    """Run a native build on the copy and retain its verified navigation fields."""
    source_bytes = read_bytes(path)
    stamp = sha256(source_bytes).hexdigest()
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as original:
        check_revision(original, expected_revision, revision(original))
        checks = dependencies(original)
        if zone_edit is not None:
            from . import scenario_zone_sets
            scenario_zone_sets.stage(original, zone_edit, allow_unbuilt=True, defer_sources=True)
        source_inputs = inputs(original, scoped=bool(bsp_mask))
        stream = scratch.open('xb')
        try:
            with stream:
                stream.write(original.tag.write_to_bytes() if zone_edit is not None else source_bytes)
            before_tool = file_stamp(scratch)
            completed = generate()
            requested = bsp_mask
            if bsp_mask:
                if type(completed) is not int or completed <= 0 or completed & ~bsp_mask:
                    raise ValueError('The native build returned an invalid BSP scope.')
                bsp_mask = completed
            if file_stamp(scratch) == before_tool:
                raise ValueError('Reach did not save rebuilt navigation.')
            checkpoint(tags_root, checks)
            with ScenarioDocument(scratch, tags_root=tags_root, game='reach', must_exist=True) as generated:
                sectors, unbound = merge_generated(original, generated, bsp_mask, all_bsps=all_bsps)
            jump_links, rail_links = link_counts(original, bsp_mask)
            covered = tuple((zi, ai) for zi, zone in enumerate(block(original.tag.root(), 'zones'))
                            for ai, area in enumerate(block(zone, 'areas')) if in_scope(value(area, 'bsp index'), bsp_mask))
            return Build(stamp, source_inputs, checks, pack(original, full=True), sectors, unbound,
                         jump_links=jump_links, bsp_mask=bsp_mask, covered_areas=covered,
                         requested_bsp_mask=requested, all_bsps=all_bsps, rail_links=rail_links)
        finally:
            scratch.unlink(missing_ok=True)
