"""Move Reach performance definitions between linked and standalone layouts."""
from . import scenario_performance_points as points, scenario_performances as performances
from .scenario_object_resource_merge import Metadata, measure
from .scenario_resources import _copy_struct, _fingerprint, _walk


GROUP = 'prf*'
BLOCK = performances.BLOCK
CHARACTERS = 'character palette'
SCRIPT_DATA = 'script data'
FOLDERS = 'editor folders'
FIELDS = ((BLOCK, BLOCK), (CHARACTERS, CHARACTERS))
SHARED = {'scripting data', 'ai objectives', 'weapon palette', 'vehicle palette'}


def tag_key(row):
    field = next(field for field in row.fields() if field.type_name == 'tag reference')
    value = field.value
    return (value[0], value[1].replace('\\', '/').casefold()) if value and value[1] else None


def character_slots(source, target, *, append, used=None):
    slots = {-1: -1}
    by_tag = {}
    for index, row in enumerate(target):
        if key := tag_key(row):
            by_tag.setdefault(key, index)
    indices = range(len(source)) if used is None else sorted(used - {-1})
    for index in indices:
        if not 0 <= index < len(source):
            continue
        row = source[index]
        key = tag_key(row)
        if key is None:
            continue
        if key not in by_tag and append:
            by_tag[key] = target.add()
            _copy_struct(row, target[by_tag[key]])
        if key in by_tag:
            slots[index] = by_tag[key]
    return slots


def remap_characters(document, row, slots):
    for actor in document.block(row, 'Actors'):
        field = actor.field('Actor type')
        if field.value not in slots:
            raise ValueError(f'Performance {row.field("name").value!r} uses a missing character palette entry.')
        field.set(slots[field.value])


def names(rows):
    return tuple(row.field('name').value for row in rows)


def shared_targets(document, rows, root):
    """Resolve the indices that Reach reads from the main scenario."""
    sections = document.block(root, 'scripting data')
    sets = document.block(sections[0], 'point sets') if len(sections) else ()
    objectives = document.block(root, 'ai objectives')
    palettes = tuple((field, document.block(root, block)) for field, block in performances.PALETTES[1:])
    result, missing = [], set()
    for row in rows:
        label = row.field('name').value
        targets = []

        def lookup(table, index, label_type):
            if index == -1:
                return None
            if not 0 <= index < len(table):
                missing.add((label, label_type, len(targets), index))
                return None
            return table[index]

        point_set = lookup(sets, row.field(points.SET).value, 'script point set')
        point_rows = () if point_set is None else document.block(point_set, 'points')
        targets.append(None if point_set is None else point_set.field('name').value)
        for field in _walk(row):
            if field.name.casefold() in points.POINTS and points.selector(field.name, field.type_name):
                point = lookup(point_rows, field.value, 'script point')
                targets.append(None if point is None else point.field('name').value)
        for assignment in document.block(row, 'tasks'):
            objective = lookup(objectives, assignment.field('objective').value, 'AI objective')
            tasks = () if objective is None else document.block(objective, 'tasks')
            task = lookup(tasks, assignment.field('task').value, 'AI task')
            targets.append((None if objective is None else objective.field('name').value,
                            None if task is None else task.field('name').value))
        for actor in document.block(row, 'Actors'):
            for field, palette in palettes:
                entry = lookup(palette, actor.field(field).value, field.lower() + ' palette entry')
                key = None if entry is None else tag_key(entry)
                if entry is not None and key is None:
                    missing.add((label, field.lower() + ' palette entry', len(targets), actor.field(field).value))
                targets.append(key)
        result.append(tuple(targets))
    return tuple(result), missing


def guard_shared(document, incoming, target, previous, baseline):
    _, missing = shared_targets(document, incoming, target)
    if missing:
        _, inherited = shared_targets(document, previous, baseline)
        new = missing - inherited
        if new:
            label, kind, _, index = min(new, key=lambda item: (item[0], item[2], item[1], item[3]))
            raise ValueError(f'Performance {label!r} uses a missing {kind} at slot {index}.')


def validate_capacity(root):
    for name in (BLOCK, CHARACTERS, FOLDERS):
        if len(root.field(name).as_block()) > performances.capacity((name,)):
            raise ValueError(f'The performance resource would exceed the Reach limit for {name}.')


def merge(document, resource, dependencies):
    root = document.tag.root()
    if {field.clean_name for field in resource.fields() if field.clean_name} != {BLOCK, CHARACTERS, FOLDERS, SCRIPT_DATA}:
        raise ValueError('The linked Performances tag has an incompatible Reach resource layout.')
    fields = (BLOCK, CHARACTERS, FOLDERS)
    before = {name: measure(root.field(name)) for name in fields}
    rows = document.block(root, BLOCK)
    incoming = document.block(resource, BLOCK)
    performances.guard_names(document, names(rows), names(incoming), read_dependencies=dependencies)
    guard_shared(document, incoming, root, rows, root)
    slots = character_slots(document.block(resource, CHARACTERS), document.block(root, CHARACTERS), append=True)
    metadata = Metadata(document, root, resource)
    rows.copy_from(incoming)
    for row in rows:
        remap_characters(document, row, slots)
        folder = row.field('editor folder')
        folder.set(metadata.folder(folder.value))
    validate_capacity(root)
    # Reach reads points from the scenario's scripting data. Keep the older
    # block and its local folders in the original resource.
    archived = legacy_point_count(document, resource)
    return tuple((name, before[name], measure(root.field(name))) for name in fields), archived


def legacy_point_count(document, resource):
    return sum(len(document.block(section, 'point sets')) for section in document.block(resource, SCRIPT_DATA))


def matches(document, original, scenario):
    """Compare definitions in the main scenario's character and folder space."""
    stored = original.root()
    if len(stored.field(BLOCK).as_block()) != len(scenario.field(BLOCK).as_block()):
        return False
    projected = document.api.TagFile.read_from_bytes(original.write_to_bytes()).root()
    slots = character_slots(document.block(stored, CHARACTERS), document.block(scenario, CHARACTERS), append=False)
    # Use a private folder table so matching can resolve split-only folders
    # without altering the scenario.
    projected.field(FOLDERS).as_block().copy_from(scenario.field(FOLDERS).as_block())
    metadata = Metadata(document, projected, stored)
    try:
        for row in document.block(projected, BLOCK):
            remap_characters(document, row, slots)
            folder = row.field('editor folder')
            folder.set(metadata.folder(folder.value))
    except ValueError:
        return False
    return (_fingerprint(projected.field(BLOCK), canonical_block_counts=True)
            == _fingerprint(scenario.field(BLOCK), canonical_block_counts=True))


def check_live(document):
    from .scenario_resource_layout import read_tag, references
    from .scenario_structure_inspection import dependency_path

    linked = [relative for _, group, relative in references(document) if group == GROUP]
    if not linked:
        return
    if len(linked) != 1:
        raise ValueError('The performance table has several split resources. Consolidate them before live editing.')
    path = dependency_path(document.tags_root, linked[0])
    try:
        resource, _ = read_tag(document, path, GROUP)
    except FileNotFoundError as exc:
        raise ValueError(f'The linked Performances resource {path.name} is missing.') from exc
    if not matches(document, resource, document.tag.root()):
        raise ValueError('Merge Performances in Scenario Resources before live editing the different split definitions.')


def sync(document, resource, original, changed, baseline):
    """Keep compact resource tables and legacy script data through ordinary saves."""
    stored, target, source = original.root(), resource.tag.root(), document.tag.root()
    incoming = document.block(stored, BLOCK)
    replace = BLOCK in changed or FOLDERS in changed
    if not replace or not matches(document, original, baseline):
        if BLOCK in changed:
            raise ValueError('Merge Performances before saving changes to the different split performance table.')
        if SHARED & changed and shared_targets(document, incoming, baseline) != shared_targets(document, incoming, source):
            raise ValueError('Merge Performances before changing the shared slots used by its split definitions.')
        return False
    rows = document.block(target, BLOCK)
    rows.copy_from(document.block(source, BLOCK))
    guard_shared(document, rows, source, incoming, baseline)
    used = {actor.field('Actor type').value for row in rows for actor in document.block(row, 'Actors')}
    src = document.block(source, CHARACTERS)
    dst = document.block(target, CHARACTERS)
    slots = character_slots(src, dst, append=True, used=used)
    metadata = Metadata(document, target, source)
    for row in rows:
        remap_characters(document, row, slots)
        folder = row.field('editor folder')
        folder.set(metadata.folder(folder.value))
    validate_capacity(target)
    updated = resource.tag.write_to_bytes() != original.write_to_bytes()
    if updated and not resource.system_path.is_relative_to(document.tags_root):
        raise ValueError('Prepare a Resource Copy or merge Performances before saving to another tag folder.')
    return updated
