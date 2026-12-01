"""Rebind authored Halo 4 scenario cluster assignments to exported BSPs."""
from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument, read_only_tags
from ..tags.cinematic_lighting_source import snapshot
from ..tags.halo4_zone_set_templates import _keys, _match_slots
from ..tags.scenario_clusters import ASSIGNMENTS, DEFAULT_ACOUSTICS, MAIN, block, indexed_rows, key
from ..tags.scenario_environment import write_record
from .halo3_environment import Environment, MAX_FLOAT, geometry, reconcile


def _palette_indices(document, template):
    mappings = {}
    for field, (_, palette) in ASSIGNMENTS.items():
        original = [snapshot(row) for row in block(template.tag.root(), palette)]
        exported = [snapshot(row) for row in block(document.tag.root(), palette)]
        if original and exported:
            # Some stock tags retain an older palette layout. Match the fields
            # both layouts actually store, such as the atmosphere fog reference.
            shared_fields = original[0].keys() & exported[0].keys()
            if shared_fields:
                original = [{name: row[name] for name in shared_fields} for row in original]
                exported = [{name: row[name] for name in shared_fields} for row in exported]
        if original == exported:
            mappings[field] = {index: index for index in range(len(original))}
            continue
        matches = {}
        for index, values in enumerate(original):
            targets = [i for i, row in enumerate(exported) if row == values]
            if len(targets) == 1:
                matches[index] = targets[0]
        mappings[field] = matches
    return mappings


def _centroids(document, row):
    return tuple(tuple(document.value(point, 'centroid').to_array())
                 for point in block(row, 'cluster centroids'))


def _rebuild(document, row, compiled, maps=None):
    def remap(field, value):
        if maps is None or value == -1:
            return value
        index = maps[field].get(value)
        if index is None:
            raise ExportCancelled(f'Template cluster {field} refers to an unmatched palette entry')
        return index

    centroids = _centroids(document, row)
    columns = {}
    for field in ASSIGNMENTS:
        values = tuple(remap(field, document.value(entry, 'type')) for entry in block(row, field))
        if values and len(values) != len(centroids):
            raise ExportCancelled(f'Cluster {field} and saved centroids have different counts')
        columns[field] = values
    assignments = tuple(zip(*(values or (-1,) * len(centroids) for values in columns.values())))
    source = Environment(document.value(row, 'bsp checksum'), centroids, assignments)
    values = reconcile(source, compiled, cleared=(-1,) * len(ASSIGNMENTS))
    return dict(checksum=compiled.checksum,
                centroids=[center if center is not None else (MAX_FLOAT,) * 3 for center in compiled.centroids],
                default=remap('acoustics', document.value(row, DEFAULT_ACOUSTICS)),
                fields={name: [cluster[i] for cluster in values] if columns[name] else []
                        for i, name in enumerate(ASSIGNMENTS)})


def _compiled_geometry(document, reference):
    with read_only_tags(), TagDocument(reference, tags_root=document.tags_root,
                                       game=document.game, must_exist=True) as bsp:
        return geometry(bsp)


def initialize_cluster_environment(document, template):
    """Seed fresh scenario records. Halo 4 stores the authored links on the scenario."""
    records = indexed_rows(template, MAIN)
    if not records:
        return 0
    source = _keys(template, 'structure bsps', 'structure bsp')
    destination = _keys(document, 'structure bsps', 'structure bsp')
    matches = [(new, records[key(source[old])]) for old, new in
               _match_slots(source, destination, geometry=True).items() if key(source[old]) in records]
    if not matches:
        return 0

    maps = _palette_indices(document, template)
    plan = []
    for index, row in sorted(matches):
        bsps = document.block(document.tag.root(), 'structure bsps')
        reference = document.reference(bsps[index], 'structure bsp')
        compiled = _compiled_geometry(document, reference)
        plan.append((reference, _rebuild(template, row, compiled, maps)))

    existing = indexed_rows(document, MAIN)
    rows = document.block(document.tag.root(), MAIN)
    for reference, record in plan:
        row = existing.get(key(reference.RelativePathWithExtension))
        if row is None:
            row = rows[rows.add()]
            document.set_reference(row, 'bsp', reference)
        write_record(document, row, record)
    document.tag_has_changes = True
    return len(plan)


def refresh_cluster_environment(document):
    """Refresh stale geometry in destination records without seeding any rows."""
    records = indexed_rows(document, MAIN)
    if not records:
        return
    for bsp in document.block(document.tag.root(), 'structure bsps'):
        reference = document.reference(bsp, 'structure bsp')
        if not document.path_exists(reference):
            continue
        row = records.get(key(reference.RelativePathWithExtension))
        if row is None:
            continue
        compiled = _compiled_geometry(document, reference)
        centers = tuple(point if point is not None else (MAX_FLOAT,) * 3 for point in compiled.centroids)
        if centers == _centroids(document, row):
            document._set_value(row, 'bsp checksum', compiled.checksum)
        else:
            write_record(document, row, _rebuild(document, row, compiled))
            document.tag_has_changes = True
