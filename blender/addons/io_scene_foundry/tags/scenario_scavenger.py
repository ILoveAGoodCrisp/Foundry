"""Reach scavenger-hunt exports and their scenario object-name references."""
from collections import Counter
from dataclasses import dataclass, replace
import json

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_light_names import read_names
from .scenario_objects import native_object_type, object_identifier, object_types


BLOCK = 'scavenger hunt objects'
TARGET = 'scenario object name index'
LIMIT = 16


@dataclass(frozen=True)
class Link:
    name: str
    slot: int = -1
    object_id: str = ''


@dataclass(frozen=True)
class Catalog:
    links: tuple[Link, ...]
    names: tuple[tuple[str, bool, str], ...]


def encode(links):
    return json.dumps([(row.name, row.slot, row.object_id) for row in links])


def decode(text):
    return tuple(Link(*row) for row in json.loads(text))


def name_rows(document):
    root = document.tag.root()
    blocks = {native_object_type('reach', name): document.block(root, name)
              for name, *_ in object_types('reach')}
    result = []
    for slot, (name, kind, index) in enumerate(read_names(root)):
        bound = kind >= 0 and index >= 0
        rows = blocks.get(kind)
        identity = None
        if bound and rows is not None and index < len(rows):
            row = rows[index]
            if document.value(row, 'name') == slot and document.value(row, 'type') != -1:
                identity = object_identifier(row)
        result.append((name, bound, identity.encode() if identity else ''))
    return tuple(result)


def rows(document):
    root = document.tag.root()
    if root.field(BLOCK) is None:
        return None
    return tuple(Link(str(document.value(row, 'exported name') or ''), document.value(row, TARGET))
                 for row in document.block(root, BLOCK))


def catalog(document):
    links = rows(document)
    if links is None:
        return None
    names = name_rows(document)
    links = tuple(replace(link, object_id=names[link.slot][2]) if 0 <= link.slot < len(names) else link
                  for link in links)
    return Catalog(links, names)


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return catalog(document)


def validate(links, before=()):
    if len(links) > LIMIT:
        raise ValueError('Reach supports up to 16 scavenger-hunt links.')
    counts = Counter(link.name.casefold() for link in links)
    previous = Counter(link.name.casefold() for link in before)
    for link in links:
        if not link.name.strip() or '\0' in link.name or len(link.name.encode('utf-8')) > 31:
            if not any(old.name == link.name for old in before):
                raise ValueError('An exported name must fit in 31 UTF-8 bytes.')
        key = link.name.casefold()
        if counts[key] > max(1, previous[key]):
            raise ValueError('Use a different exported name for each scavenger-hunt link.')


def target_slots(names):
    return {object_id: index for index, (_, _, object_id) in enumerate(names) if object_id}


def resolve(links, names, slots, before=()):
    validate(links, before)
    result = []
    for link in links:
        slot = slots.get(link.object_id, -1) if link.object_id else link.slot
        if link.object_id and slot == -1:
            raise ValueError(f'{link.name}: assign an existing named scenario object or clear the target.')
        if slot != -1 and (not 0 <= slot < len(names) or not names[slot]):
            if link not in before:
                raise ValueError(f'{link.name}: choose a valid scenario object-name slot.')
        result.append(Link(link.name, slot))
    return tuple(result)


def stage(document, before, edit):
    """Resolve against the final object-name table, after placement edits."""
    if before is None and edit is None:
        return None
    current = rows(document)
    if current is None:
        if edit is not None:
            raise ValueError('This scenario tag layout does not support scavenger-hunt links.')
        return None
    if edit is not None:
        baseline, wanted = edit
        if current != tuple(Link(link.name, link.slot) for link in baseline):
            raise ValueError('Scavenger-hunt links changed on disk. Reload them before saving.')
    else:
        wanted = baseline = before.links
    names = name_rows(document)
    slots = target_slots(names)
    desired = resolve(wanted, tuple(name for name, _, _ in names), slots, baseline)
    if before is not None:
        for link in desired:
            slot = link.slot
            if (0 <= slot < len(before.names) and before.names[slot][1]
                    and (slot >= len(names) or not names[slot][1])):
                raise ValueError(f'{link.name}: clear or reassign the scavenger link before retiring its object name.')
    if edit is None and desired == current:
        if before is not None and names != before.names:
            return catalog(document)
        return None
    block = document.block(document.tag.root(), BLOCK)
    while len(block) > len(desired):
        block.delete(len(block) - 1)
    for index, after in enumerate(desired):
        if index >= len(block):
            row = block[block.add()]
        elif current[index] == after:
            continue
        else:
            row = block[index]
        document.required_field(row, 'exported name').set(after.name)
        document.required_field(row, TARGET).set(after.slot)
    return catalog(document)
