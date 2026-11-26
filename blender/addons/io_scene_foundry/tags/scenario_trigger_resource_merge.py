"""Merge Reach trigger resources while preserving trigger identities and references."""
from collections import defaultdict
from pathlib import PureWindowsPath

from . import scenario_named_locations as locations, scenario_volumes as volumes
from .scenario_markers import block_definition
from .scenario_object_resource_merge import Metadata, measure
from .scenario_resources import _fingerprint
from .scenario_save_history import read_bytes, revision
from .scenario_structure_inspection import dependency_path


GROUP = 'trg*'
FIELDS = tuple((name, name) for name in (volumes.BLOCK, volumes.COLLISION, locations.BLOCK))
FOLDERS = 'editor folders'
DERIVED = ('scenario kill triggers', 'scenario safe zone triggers', 'scenario requisition triggers',
           'zone set switch trigger volumes')
GEOMETRY = ('type', 'node name', *volumes.TRANSFORM_FIELDS, 'z sink', 'sector points')


def records(document, root, object_slots=None):
    result = []
    for row in document.block(root, volumes.BLOCK):
        attachment = row.field('object name').value
        if object_slots is not None:
            attachment = object_slots[attachment]
        geometry = (attachment, *(_fingerprint(row.field(field), canonical_block_counts=True) for field in GEOMETRY))
        result.append((row.field('name').value, geometry))
    return tuple(result)


def guard_paired_save(document, root, resource, changed):
    if changed & {volumes.BLOCK, volumes.COLLISION}:
        names = attachments(document, root, resource)
        if records(document, root) != records(document, resource, names):
            raise ValueError('Merge Trigger Volumes before saving changes to the different split trigger geometry.')
    if locations.BLOCK in changed and locations.read(document, root) != locations.read(document, resource):
        raise ValueError('Merge Trigger Volumes before saving changes to the different split named locations.')


def slots(previous, incoming):
    """Match equal shapes first so a reordered duplicate keeps its own index."""
    result, used = {}, set()

    def remaining(rows, excluded, key):
        groups = defaultdict(list)
        for i, (name, shape) in enumerate(rows):
            if i not in excluded:
                groups[key(name.casefold(), shape)].append(i)
        return groups

    def pair(old, new):
        for before, after in zip(old, new):
            result[before] = after
            used.add(after)

    key = lambda label, shape: (label, shape)
    exact = remaining(incoming, used, key)
    for signature, old in remaining(previous, result, key).items():
        pair(old, exact.get(signature, ()))

    key = lambda label, shape: label
    by_name = remaining(incoming, used, key)
    for name, old in remaining(previous, result, key).items():
        new = by_name.get(name)
        if new:
            if (len(old), len(new)) != (1, 1) and old != new:
                raise ValueError(f'Split trigger {name!r} has ambiguous duplicate volumes.')
            pair(old, new)

    # A unique unchanged shape can carry a renamed trigger forward.
    key = lambda label, shape: shape
    by_shape = remaining(incoming, used, key)
    for shape, old in remaining(previous, result, key).items():
        new = by_shape.get(shape)
        if len(old) == 1 and new and len(new) == 1:
            pair(old, new)
    return {i: result.get(i, -1) for i in range(len(previous))}


def attachments(document, root, resource):
    local = document.block(resource, 'object names')
    main = document.block(root, 'object names')
    by_name = defaultdict(list)
    for i, row in enumerate(main):
        if label := row.field('name').value:
            by_name[label.casefold()].append(i)
    mapping = {-1: -1}
    for row in document.block(resource, volumes.BLOCK):
        index = row.field('object name').value
        if index in mapping:
            continue
        if not 0 <= index < len(local):
            raise ValueError(f'Split trigger {row.field("name").value!r} uses a missing object name.')
        label = local[index].field('name').value
        targets = by_name[label.casefold()]
        if len(targets) != 1:
            raise ValueError(f'Split trigger attachment {label!r} needs a unique named scenario object.')
        mapping[index] = targets[0]
    return mapping


def location_dependencies(document, incoming, existing):
    locations.validate_edit(existing, incoming)
    required = {row.name for row in incoming if row not in existing}
    if not required:
        return
    reference = document.reference(document.tag.root(), locations.GLOBALS)
    if reference is None:
        raise ValueError('Assign Location Name Globals before merging new named location volumes.')
    relative = reference.RelativePathWithExtension
    path = dependency_path(document.tags_root, relative)
    data = read_bytes(path)
    tag = document.api.TagFile.read_from_bytes(data)
    if tag.group_tag != 'locs':
        raise ValueError('The scenario needs a Location Name Globals tag.')
    names = {row.field('name').value for row in document.block(tag.root(), 'location names')}
    if missing := required - names:
        raise ValueError(f'The location name {min(missing)!r} is missing from Location Name Globals.')
    yield document.tags_root.joinpath(*PureWindowsPath(relative).parts), path, revision(data)


def merge(document, resource, dependencies):
    root = document.tag.root()
    expected = {FOLDERS, 'object names', *(name for name, _ in FIELDS)}
    if {field.clean_name for field in resource.fields() if field.clean_name} != expected:
        raise ValueError('The linked Trigger Volumes tag has an incompatible Reach resource layout.')
    previous = records(document, root)
    before = {field: measure(root.field(field))
              for field in (volumes.BLOCK, volumes.COLLISION, locations.BLOCK, FOLDERS, *DERIVED,
                            'hs syntax datums', 'source files', 'flocks', 'orders', 'scenario location name triggers')
              if root.field(field) is not None}
    attachment_slots = attachments(document, root, resource)
    metadata = Metadata(document, root, resource)
    target = document.block(root, volumes.BLOCK)
    source = document.block(resource, volumes.BLOCK)
    if len(source) > block_definition('reach', volumes.BLOCK)['max_count']:
        raise ValueError('The split trigger volumes exceed the Reach row limit.')
    kill_slots = tuple(row.field('kill trigger volume').value for row in target)
    target.copy_from(source)
    for row in target:
        attachment = row.field('object name')
        attachment.set(attachment_slots[attachment.value])
        folder = row.field('editor folder')
        folder.set(metadata.folder(folder.value))
    if len(metadata.folders) > block_definition('reach', FOLDERS)['max_count']:
        raise ValueError('Merging triggers would exceed the Reach editor folder limit.')
    incoming = records(document, root)
    mapping = slots(previous, incoming)
    original_slots = {new: old for old, new in mapping.items() if new >= 0}
    zone_names = volumes.behaviour.zones(document)
    for i, row in enumerate(target):
        name, geometry = incoming[i]
        old = previous[original_slots[i]] if i in original_slots else None
        if old is None or name != old[0]:
            volumes.behaviour.validate(name, zone_names)
        if (old is None or geometry != old[1]) and row.field('type').value in {volumes.BOX, volumes.SECTOR}:
            volume = volumes.read_volume(document, row, i)
            volumes.validate(volume)
            if isinstance(volume, volumes.TriggerSector):
                volumes.scenario_sectors.patch(document, row, volumes.scenario_sectors.counterclockwise(volume))
    if tuple(shape for _, shape in previous) != tuple(shape for _, shape in incoming):
        document.block(root, volumes.COLLISION).clear()
    if any(old != new for old, new in mapping.items()):
        volumes.remap_references(document, mapping, removed_names=tuple(name for name, _ in previous),
                                 skip_blocks=DERIVED)
    volumes.behaviour.stage_names(document, [name for name, _ in previous],
                                  {old: incoming[new][0] for old, new in mapping.items() if new >= 0},
                                  read_dependencies=dependencies)
    if tuple(name for name, _ in previous) != tuple(name for name, _ in incoming):
        volumes.behaviour.rebuild(document)
    else:
        for row, slot in zip(target, kill_slots, strict=True):
            row.field('kill trigger volume').set(slot)

    dependencies.extend(location_dependencies(document, locations.read(document, resource), locations.read(document)))
    document.block(root, locations.BLOCK).copy_from(document.block(resource, locations.BLOCK))
    return tuple((name, summary, measure(root.field(name))) for name, summary in before.items())
