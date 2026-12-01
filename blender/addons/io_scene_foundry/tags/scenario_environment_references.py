"""Environment palette references outside the compiled cluster records."""
from copy import deepcopy

from . import scenario_clusters as clusters

# Verified Reach schema. Geometry and other properties remain untouched.
FIELDS = {
    'acoustic sectors': {'acoustics': 'acoustics palette'},
    'acoustic transitions': {'sample 0': 'acoustics palette', 'sample 1': 'acoustics palette'},
    'atmosphere dumplings': {'atmosphere': 'atmosphere'},
    'weather dumplings': {'weather': 'weather palette'},
}
LABELS = {'acoustic sectors': 'Acoustic sector', 'acoustic transitions': 'Acoustic transition',
          'atmosphere dumplings': 'Atmosphere volume', 'weather dumplings': 'Weather volume'}


def snapshot(document):
    return {block: [{field: clusters.read_value(row, field) for field in fields}
                    for row in clusters.block(document.tag.root(), block)] for block, fields in FIELDS.items()}


def validate(model):
    references = model.get('references')
    if references is None:
        return  # Older Blender drafts can still edit/append existing presets.
    if references.keys() != FIELDS.keys():
        raise ValueError('Invalid local environment references; reload Cluster Data')
    for block, rows in references.items():
        for row in rows:
            if row.keys() != FIELDS[block].keys():
                raise ValueError('Invalid local environment reference fields')
            for field, value in row.items():
                if type(value) is not int or not -1 <= value < len(model['palettes'][FIELDS[block][field]]):
                    raise ValueError(f'{LABELS[block]} references a missing preset')


def same_shape(before, after, *, skip=()):
    if before.keys() != after.keys() or any(len(before[b]) != len(after[b]) for b in before if b not in skip):
        raise ValueError('Environment volumes or acoustic sectors changed; reload Cluster Data')


def remap(model, indices):
    result = deepcopy(model)
    for record in result['clusters'].values():
        for field, (_, palette) in clusters.FIELDS.items():
            def mapped(value): return indices[palette][value] if value >= 0 else value
            if field == clusters.DEFAULT_ACOUSTICS:
                record['default'] = mapped(record['default'])
            else:
                record['fields'][field] = [mapped(v) for v in record['fields'][field]]
    for block, rows in result.get('references', {}).items():
        for row in rows:
            for field, value in row.items():
                if value >= 0: row[field] = indices[FIELDS[block][field]][value]
    return result


def uses(model, palette, index):
    return tuple((block, i, field) for block, rows in model.get('references', {}).items()
                 for i, row in enumerate(rows) for field, value in row.items()
                 if FIELDS[block][field] == palette and value == index)


def stage(document, before, after, *, skip=()):
    same_shape(before, after, skip=skip)
    count = 0
    for block, rows in after.items():
        if block in skip:continue
        target = clusters.block(document.tag.root(), block)
        for i, row in enumerate(rows):
            for field, value in row.items():
                if value != before[block][i][field]:
                    target[i].field(field).set(value)
                    count += 1
    return count
