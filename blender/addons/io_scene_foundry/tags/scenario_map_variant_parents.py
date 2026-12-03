"""Resolve Reach Forge parent references between placement IDs and scenario name slots."""
from collections import Counter

from .scenario_objects import name_metadata, native_field, native_object_type, object_identifier, object_types

GROUP = ('multiplayer data', 'map variant parent')
PATH = (*GROUP, 'parent object')
OPAQUE = 'name-slot:'


def named_slots(entries):
    pairs = list(entries)
    ids = Counter(identity for identity, _ in pairs)
    slots = Counter(slot for _, slot in pairs)
    return {identity: slot for identity, slot in pairs if slot >= 0 and ids[identity] == slots[slot] == 1}


def reference(slot, owners):
    if slot == -1:
        return ''
    return owners.get(slot, f'{OPAQUE}{slot}')


def slot_for(ref, slots, name):
    if not ref:
        return -1
    if ref not in slots:
        raise ValueError(f'{name}: choose a named Map Variant Parent in this scenario or clear the assignment.')
    return slots[ref]


def check_cycles(before, after):
    for child, ref in after.items():
        if not ref or ref == before.get(child):
            continue
        seen = {child}
        while ref and ref in after:
            if ref in seen:
                raise ValueError('The Map Variant Parent assignment would create a cycle.')
            seen.add(ref)
            ref = after[ref]


def snapshot(document, *, preserve_slots=()):
    """Read just IDs, names and Forge links, including placements outside the export selection."""
    root = document.tag.root()
    name_rows = document.block(root, 'object names')
    names = [document.value(row, 'name') for row in name_rows]
    entries, children = [], []
    for block, *_ in object_types('reach'):
        for index, row in enumerate(document.block(root, block)):
            if document.value(row, 'type') == -1 or (identity := object_identifier(row)) is None:
                continue
            key = identity.encode()
            slot = document.value(row, 'name')
            entries.append((key, slot if 0 <= slot < len(names) and names[slot] else -1))
            field = native_field(row, PATH, required=False)
            if field is not None:
                children.append((key, block, index, field.value))
    slots = named_slots(entries)
    owners = {slot: key for key, slot in slots.items()}
    ids = Counter(key for key, _ in entries)
    # Preserve unrelated duplicate-ID rows independently. They cannot be chosen as a parent.
    links = {key if ids[key] == 1 else (block, index): (block, index, raw, reference(raw, owners))
             for key, block, index, raw in children}
    opaque = set(preserve_slots)
    opaque.update(raw for _, _, raw, ref in links.values() if ref.startswith(OPAQUE))
    signatures = {slot: (names[slot], *(f.value for f in name_metadata(name_rows[slot], 'reach')))
                  if 0 <= slot < len(names) else None for slot in opaque}
    return slots, links, signatures


def parent_catalog(document):
    """Named placements and their Forge links for browsing a partially imported scene."""
    slots, rows, _ = snapshot(document)
    root = document.tag.root()
    names = document.block(root, 'object names')
    blocks = {native_object_type('reach', block): (block, palette) for block, palette, *_ in object_types('reach')}
    choices = {}
    for key, slot in slots.items():
        row = names[slot]
        kind, index = name_metadata(row, 'reach')
        options = kind.options()
        category = blocks.get(options.current if options is not None else kind.value)
        if category is None:
            continue
        block, palette = category
        placements = document.block(root, block)
        if not 0 <= index.value < len(placements):
            continue
        placement = placements[index.value]
        identity = object_identifier(placement)
        if identity is None or identity.encode() != key:
            continue
        definitions = document.block(root, palette)
        entry = document.value(placement, 'type')
        if 0 <= entry < len(definitions) and (definition := document.reference(definitions[entry], 'name')) is not None:
            choices[key] = document.value(row, 'name'), definition.RelativePathWithExtension
    return choices, {key: record[3] for key, record in rows.items() if isinstance(key, str)}


def reconcile(document, before, requested):
    _, previous, old_opaque = before
    slots, rows, opaque = snapshot(document, preserve_slots=old_opaque)
    old_links = {key: row[3] for key, row in previous.items()}
    links = {}
    writes = []
    occupied = set(slots.values())
    for key, (block, index, raw, _) in rows.items():
        ref = requested.get(key)
        if ref is None:
            ref = old_links.get(key, '')
        links[key] = ref
        if ref.startswith(OPAQUE):
            if ref != old_links.get(key):
                raise ValueError('Choose a named Map Variant Parent before copying an unresolved assignment.')
            target = previous[key][2]
            if target in occupied or opaque[target] != old_opaque[target]:
                raise ValueError('An unresolved Map Variant Parent name slot changed. Clear or replace its assignment first.')
        else:
            target = slot_for(ref, slots, f'{block}[{index}]')
        if raw != target:
            writes.append((block, index, target))
    check_cycles(old_links, links)
    for block, index, target in writes:
        native_field(document.block(document.tag.root(), block)[index], PATH).set(target)
