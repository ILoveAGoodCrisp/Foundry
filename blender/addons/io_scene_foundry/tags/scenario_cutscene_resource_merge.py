"""Merge Reach cutscene sources while preserving authored index references."""
from collections import Counter, defaultdict, deque

from . import scenario_mission as mission
from .scenario_markers import block_definition, scenario_schema
from .scenario_object_resource_merge import Metadata, measure
from .scenario_script_point_sources import stage_renames


GROUP = 'cin*'
FIELDS = (('cinematics', 'cinematics'), ('flags', 'cutscene flags'),
          ('camera points', 'cutscene camera points'), ('recorded animations', 'recorded animations'))
RECORDING = 'cutscene_recording'


def ordered_slots(before, incoming, label):
    if before == incoming:
        order = list(range(len(incoming)))
        return order, dict(enumerate(order))
    available = defaultdict(deque)
    for i, key in enumerate(incoming):
        available[key].append(i)
    previous = Counter(before)
    if any(key and (len(candidates) > 1 or previous[key] > 1) for key, candidates in available.items()):
        raise ValueError(f'Split {label} have ambiguous matching names or tags.')
    order, slots = [], {}
    for i, key in enumerate(before):
        slots[i] = None
        if available[key]:
            slots[i] = len(order)
            order.append(available[key].popleft())
    order.extend(sorted(i for remaining in available.values() for i in remaining))
    return order, slots


def cinematic_paths(document, root):
    return tuple(ref.RelativePathWithExtension.replace('\\', '/') if (ref := document.reference(row, 'name')) else ''
                 for row in document.block(root, 'cinematics'))


def remap_zones(document, root, names, mapping, new_count):
    old_slots = (1 << len(names)) - 1
    new_slots = (1 << new_count) - 1
    for row in document.block(root, 'zone sets'):
        field = row.field('cinematic zones')
        original = field.value & 0xffffffff
        # Keep legacy bits outside the two known index ranges. A bit already
        # present beyond the original range must not assign a newly added tag.
        result = original & ~(old_slots | new_slots)
        for old, new in mapping.items():
            if not original & (1 << old):
                continue
            if new is None:
                raise ValueError(f'Zone set {row.field("name").value!r} still uses cinematic {names[old]!r}.')
            result |= 1 << new
        if result != original:
            field.set(result)


def merge(document, resource, dependencies):
    root = document.tag.root()
    changed_fields = ('editor folders', 'zone sets', 'hs syntax datums', *(name for _, name in FIELDS))
    before = {name: measure(root.field(name)) for name in changed_fields}
    metadata = Metadata(document, root, resource)
    for index in range(len(metadata.source_folders)):
        metadata.folder(index)
    if len(metadata.folders) > block_definition('reach', 'editor folders')['max_count']:
        raise ValueError('Merging would exceed the Reach editor folder limit.')

    keys = {name: kind for kind, name in mission.BLOCKS.items() if kind in mission.TYPES}
    keys['recorded animations'] = RECORDING
    mapped, labels = {}, {}
    for local, name in FIELDS:
        rows = document.block(root, name)
        source = document.block(resource, local)
        if len(source) > block_definition('reach', name)['max_count']:
            raise ValueError(f'The split {name} exceed the Reach row limit.')
        if name == 'cinematics':
            previous = cinematic_paths(document, root)
            incoming = cinematic_paths(document, resource)
        else:
            previous = tuple(r.field('name').value for r in rows)
            incoming = tuple(r.field('name').value for r in source)
        order, slots = ordered_slots(tuple(s.casefold() for s in previous), tuple(s.casefold() for s in incoming), name)
        if name == 'cinematics':
            remap_zones(document, root, previous, slots, len(order))
        else:
            kind = keys[name]
            mapped[kind], labels[kind] = slots, previous

        rows.copy_from(source)
        if order != list(range(len(rows))):
            snapshots = [rows.snapshot(i) for i in order]
            rows.clear()
            for saved in snapshots:
                rows.paste(len(rows), saved)
        if name == mission.BLOCKS['FLAG']:
            for row in rows:
                folder = row.field('editor folder')
                folder.set(metadata.folder(folder.value))

    enum = scenario_schema('reach')['enums_flags']['hs_types_enum']['options']
    types = {**mission.TYPES, RECORDING: enum.index(RECORDING)}
    hs_types = {**mission.HS_TYPES, RECORDING: RECORDING}
    for field, target in mission.script_index_updates(document, mapped, labels, types=types, hs_types=hs_types):
        field.set(target)
    for kind, slots in mapped.items():
        retired = {labels[kind][i].casefold(): None for i, target in slots.items() if target is None and labels[kind][i]}
        stage_renames(document, retired, reference_type=hs_types[kind],
                      positions=mission.POSITIONS.get(hs_types[kind], {}), read_dependencies=dependencies)
    return tuple((name, before[name], measure(root.field(name))) for name in changed_fields)
