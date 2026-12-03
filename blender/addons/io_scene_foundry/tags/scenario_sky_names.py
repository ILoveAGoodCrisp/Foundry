"""Author sky labels while preserving existing scenario object-name slots."""
from functools import lru_cache

from . import scenario_light_names as names
from .scenario_ai import block, value
from .scenario_markers import field_name, scenario_schema

OPERANDS = {fn: {1: (0,)} for fn in ('object_create', 'object_create_clone', 'object_create_anew', 'object_create_if_necessary')}
OPERANDS['object_create_variant'] = {2: (0,)}


def check_label(label):
    if not isinstance(label, str) or not names.SHAPE.fullmatch(label):
        raise ValueError('Use 1–127 letters, digits or underscores for the sky name, starting with a letter or underscore.')


@lru_cache(maxsize=1)
def placement_blocks():
    schema = scenario_schema('reach')
    root = schema['structs'][schema['blocks'][schema['block']]['struct']]
    return tuple(field_name(spec['name']) for spec in root['fields'] if spec['type'] == 'block'
                 and field_name(spec['name']) != 'skies' and any(
                     field_name(f.get('name')) == 'name' and f.get('definition') == names.DEFINITION
                     for f in schema['structs'][schema['blocks'][spec['definition']]['struct']]['fields']))


def check(document, catalog, index, label):
    row = catalog.skies[index]
    root = document.tag.root()
    table = names.read_names(root)
    if (not row.label or not 0 <= row.name < len(table) or table[row.name] != (row.label, -1, -1)
            or sum(other.name == row.name for other in catalog.skies) != 1):
        raise ValueError('Select a sky with its own saved scenario name.')
    if not names.SHAPE.fullmatch(row.label):
        raise ValueError('This legacy sky name cannot be restored through Live View. Keep its saved spelling.')
    check_label(label)
    for category in placement_blocks():
        if any(value(placement, 'name') == row.name for placement in block(root, category)):
            raise ValueError('Another scenario placement owns this sky name. Give that placement a separate name first.')
    check_available(document, label, owned=row.name, previous=row.label)


def check_available(document, label, *, owned=-1, previous=''):
    from .scenario_resources import _references
    from .scenario_save_history import read_bytes
    from .scenario_structure_inspection import dependency_path
    check_label(label)
    affected = {label.casefold()}
    if previous:
        affected.add(previous.casefold())
    root = document.tag.root()
    if any(i != owned and name.casefold() in affected for i, (name, _, _) in enumerate(names.read_names(root))):
        raise ValueError('The sky name is shared or the replacement is already used in the scenario.')

    # Split placement resources can contain rows absent from the main tag.
    # Their compact name tables would otherwise follow the main rename.
    for ref, _ in _references(document, existing_only=False):
        source = dependency_path(document.tags_root, ref.RelativePathWithExtension)
        tag = document.api.TagFile.read_from_bytes(read_bytes(source))
        if tag.group_tag == 'sky*':
            from .scenario_lighting_resource_merge import matches
            if not matches(document, root, tag.root(), 'sky*'):
                raise ValueError('Merge the linked sky resource before renaming a sky.')
            if not source.is_relative_to(document.tags_root.resolve()):
                raise ValueError('Prepare a local copy of the linked sky resource before renaming a sky.')
            continue
        local = tag.root().field('names') or tag.root().field('object names')
        if local is not None and any((value(entry, 'name') or '').casefold() in affected for entry in local.as_block()):
            raise ValueError(f'{ref.ShortName} uses the sky name in a separate resource. Resolve its ownership before renaming.')


def changes(before, after):
    return [(i, old, new) for i, (old, new) in enumerate(zip(before.skies, after.skies))
            if old.name >= 0 and new.label is not None and old.label != new.label]


def assignments(before, after):
    return [(i, row.label) for i, row in enumerate(after.skies) if row.label and row.name == -1
            and (i >= len(before.skies) or before.skies[i].name == -1)]


def script_sources(document, renames, *, validate_only=False):
    from . import scenario_script_point_sources as sources
    sources.stage_renames(document, renames, reference_type='object_name', positions=OPERANDS,
                          reject_unverified=True, validate_only=validate_only)


def stage(document, before, after):
    renamed = changes(before, after)
    added = assignments(before, after)
    if not renamed and not added:
        return {}
    labels = [new.label.casefold() for _, _, new in renamed] + [label.casefold() for _, label in added]
    if len(set(labels)) != len(labels):
        raise ValueError('Each named sky needs a distinct scenario name.')
    table = block(document.tag.root(), names.TABLE)
    if len(table) + len(added) > names.LIMIT:
        raise ValueError('All 2,048 scenario name slots are reserved.')
    for i, _, new in renamed:
        check(document, before, i, new.label)
    for _, label in added:
        check_available(document, label)
    if renamed:
        script_sources(document, {old.label.casefold(): new.label for _, old, new in renamed})
    for _, old, new in renamed:
        table[old.name].field('name').set(new.label)
    indices = {}
    for index, label in added:
        slot = table.add()
        for field, entry in zip(('name', 'object_type', 'scenario_datum_index'), (label, -1, -1)):
            table[slot].field(field).set(entry)
        indices[index] = slot
    return indices
