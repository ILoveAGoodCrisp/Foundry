"""Initialize authored zone sets against the rebuilt scenario slots."""
from collections import Counter
from pathlib import PureWindowsPath

from .scenario_resources import _copy_field


_MEMBERSHIPS = (
    ('bsp zone flags', 'structure bsps', 'structure bsp', True),
    ('structure design zone flags', 'structure designs', 'structure design', True),
    ('required designer zones', 'designer zones', 'name', False),
    ('cinematic zones', 'cinematics', 'name', False),
)

_AUTHORED_FIELDS = (
    'name', 'flags', 'world bounds min', 'world bounds max', 'sky clear color',
    'cinematic soundbank', 'budget overrides', 'lipsync sounds',
)


def _keys(document, block_name, field_name):
    field = document.tag.root().field(block_name)
    if field is None:
        return []
    keys = []
    for row in field.as_block():
        entry = row.field(field_name)
        if entry is None:
            keys.append('')
        elif entry.type_name == 'tag reference':
            reference = document.reference(row, field_name)
            keys.append(reference.RelativePathWithExtension.casefold() if reference else '')
        else:
            keys.append(str(entry.value or '').casefold())
    return keys


def _unique_matches(source, destination):
    source_counts, destination_counts = Counter(source), Counter(destination)
    slots = {key: i for i, key in enumerate(destination) if key and destination_counts[key] == 1}
    return {i: slots[key] for i, key in enumerate(source) if source_counts[key] == 1 and key in slots}


def _match_slots(source, destination, geometry, *, allow_single_rename=True):
    matches = _unique_matches(source, destination)
    if not geometry:
        return matches
    # Exported tags live under the new asset path. Imported BSP and design
    # region names normally carry the source tag basename.
    source_names = [PureWindowsPath(key).stem for key in source]
    destination_names = [PureWindowsPath(key).stem for key in destination]
    used = set(matches.values())
    for old, new in _unique_matches(source_names, destination_names).items():
        if old not in matches and new not in used:
            matches[old] = new
    if allow_single_rename and not matches and len(source) == len(destination) == 1 and source[0] and destination[0]:
        matches[0] = 0
    return matches


def initialize_zone_sets(document, template):
    """Copy authored rows only, trimming memberships to exported content."""
    source = template.block(template.tag.root(), 'zone sets')
    if not len(source):
        return 0
    mappings = {
        mask: _match_slots(_keys(template, block, field), _keys(document, block, field), geometry)
        for mask, block, field, geometry in _MEMBERSHIPS
    }

    included = {}
    for index, zone in enumerate(source):
        original = {name: int(field.value or 0) if (field := zone.field(name)) is not None else 0
                    for name in mappings}
        remapped = {
            name: sum(1 << new for old, new in indices.items() if new < 32 and original[name] & (1 << old))
            for name, indices in mappings.items()
        }
        if not any(original.values()) or any(remapped.values()):
            included[index] = remapped

    indexes = {old: new for new, old in enumerate(included)}
    target = document.block(document.tag.root(), 'zone sets')
    target.clear()
    for old, masks in included.items():
        row = source[old]
        slot = target.add()
        for name, mask in masks.items():
            field = target[slot].field(name)
            if field is not None:
                field.set(mask)
        for name in ('pvs index', 'audibility index'):
            field = target[slot].field(name)
            if field is not None:
                field.set(-1)
        previous, hint = row.field('hint previous zone set'), target[slot].field('hint previous zone set')
        if previous is not None and hint is not None:
            hint.set(indexes.get(previous.value, -1))
        for name in _AUTHORED_FIELDS:
            original, destination = row.field(name), target[slot].field(name)
            if original is not None and destination is not None:
                _copy_field(original, destination)
    document.tag_has_changes = True
    return len(included)
