"""Prepare a disposable Reach scenario around recompiled structure tags."""
from pathlib import Path, PureWindowsPath
from shutil import copyfile

from . import scenario_cluster_reconcile as reconcile, scenario_clusters as clusters
from . import scenario_pathfinding as pathfinding, scenario_zone_visibility as visibility
from .backend import TagDocument
from .scenario_ai import block, value
from .scenario_environment import write_record
from .scenario_resources import _walk


def key(reference):
    group, path = reference
    return group, PureWindowsPath(path or '').as_posix().casefold()


def project_cluster_records(document, field, geometry):
    unresolved = set()
    for row in block(document.tag.root(), field):
        if (reference := row.field('bsp').value) is None or (compiled := geometry.get(key(reference))) is None:
            continue
        centers = [value(point, 'centroid').to_array() for point in block(row, 'cluster centroids')]
        if value(row, 'bsp checksum') == compiled['checksum'] and centers == compiled['centroids']:
            continue
        fields = {name: [value(item, 'type') for item in block(row, name)] for name in clusters.ASSIGNMENTS}
        populated = {name: column for name, column in fields.items() if column}
        source = dict(centroids=centers, default=value(row, clusters.DEFAULT_ACOUSTICS), fields=populated)
        try:
            desired, _ = reconcile.reconcile(source, compiled)
        except reconcile.AmbiguousAssignments:
            unresolved.add(key(reference))
            continue
        write_record(document, row, desired)
    return unresolved


def relocate(document, compiled_seams, folder, resource_paths):
    """Copy only to the private folder and keep each authored BSP slot."""
    root = document.tag.root()
    references = block(root, 'structure bsps')
    replacements, geometry = {}, {}
    roles = (('structure bsp', 'local structure bsp', 'scenario_structure_bsp'),
             ('structure lighting_info', 'local structure lighting_info', 'scenario_structure_lighting_info'))
    for entry in references:
        original = document.reference(entry, 'structure bsp')
        if original is None:
            continue
        name = PureWindowsPath(original.RelativePathWithExtension).stem
        for main, local, extension in roles:
            candidate = folder / f'{name}.{extension}'
            copyfile(compiled_seams.with_name(candidate.name), candidate)
            group = document.api.parse_group_tag('sbsp' if main == 'structure bsp' else 'stli')
            path = str(candidate.relative_to(document.tags_root).with_suffix(''))
            if main == 'structure bsp':
                with TagDocument(candidate, tags_root=document.tags_root, game='reach', must_exist=True) as compiled:
                    compiled_geometry = reconcile.geometry(compiled)
            for field in (entry.field(main), entry.field(local)):
                if field.value is not None:
                    lookup = key(field.value)
                    target = group, path
                    if replacements.setdefault(lookup, target) != target:
                        raise ValueError('A structure tag is referenced by multiple incompatible BSP slots.')
                    if main == 'structure bsp':
                        geometry[lookup] = compiled_geometry
            # A standalone build can supply lighting info when the old BSP had none.
            if entry.field(main).value is None:
                document.set_reference(entry, main, candidate)

    seam = folder / compiled_seams.name
    copyfile(compiled_seams, seam)
    document.set_reference(root, 'structure seams', seam)
    document.set_reference(root, 'local structure seams', None)
    document.set_reference(root, 'new lightmaps', None)
    for name in (visibility.PVS, visibility.AUDIO, pathfinding.PATH_DATA):
        block(root, name).clear()
    for zone in block(root, 'zone sets'):
        zone.field('pvs index').set(-1)
        zone.field('audibility index').set(-1)
        block(zone, visibility.FOG).clear()
    for zone in block(root, 'zones'):
        for point in block(zone, 'firing positions'):
            for field in pathfinding.POINT_RUNTIME:
                point.field(field).set(-1)

    def rewrite(source):
        for field in _walk(source.tag.root()):
            if (field.type_name == 'tag reference' and field.value is not None
                    and (target := replacements.get(key(field.value))) is not None):
                field.set(target)

    unresolved = project_cluster_records(document, clusters.MAIN, geometry)
    rewrite(document)
    for resource_path in resource_paths:
        with TagDocument(resource_path, tags_root=document.tags_root, game='reach', must_exist=True) as resource:
            if resource_path.suffix.casefold() == '.scenario_cluster_data_resource':
                unresolved.update(project_cluster_records(resource, clusters.SPLIT, geometry))
            rewrite(resource)
            resource.tag.write_atomic(resource_path)
    return tuple(sorted({PureWindowsPath(path).name for _, path in unresolved}))
