"""Resolve authored trigger anchors to the current object-name namespace."""
from collections import Counter
from dataclasses import dataclass

from ..scenario_object_identity import ObjectIdentifier
from .scenario_attachment_markers import Catalog
from .scenario_objects import object_identifier, object_types


@dataclass(frozen=True)
class Anchor:
    identifier: str
    node: str

    def validate(self):
        identity = ObjectIdentifier.decode(self.identifier)
        if not isinstance(identity, ObjectIdentifier):
            raise ValueError('Choose a named Reach scenario object for the trigger anchor.')
        if not self.node or not self.node.isascii() or len(self.node) > 127 or '\0' in self.node:
            raise ValueError('Choose an existing model node for the trigger anchor.')


@dataclass(frozen=True)
class Target:
    slot: int
    name: str
    definition: str


class Resolver:
    def __init__(self, document, targets):
        self.targets = targets
        self.identities = {target.slot: identity for identity, target in targets.items()}
        self.catalog = Catalog(document)

    @classmethod
    def from_document(cls, document):
        root = document.tag.root()
        names = document.block(root, 'object names')
        choices = []
        for category, palette_name, *_ in object_types(document.game):
            if root.field(category) is None:
                continue
            palette = document.block(root, palette_name)
            for row in document.block(root, category):
                slot = document.value(row, 'name')
                if not 0 <= slot < len(names) or not (name := document.value(names[slot], 'name')):
                    continue
                selected = document.value(row, 'type')
                if not 0 <= selected < len(palette):
                    continue
                identity = object_identifier(row)
                definition = document.reference(palette[selected], 'name')
                if identity is not None and definition is not None:
                    choices.append((identity.encode(), Target(slot, name, definition.RelativePathWithExtension)))
        counts = Counter(identity for identity, _ in choices)
        slots = Counter(target.slot for _, target in choices)
        return cls(document, {identity: target for identity, target in choices
                              if counts[identity] == slots[target.slot] == 1})

    def anchor(self, slot, node):
        identity = self.identities.get(slot)
        return Anchor(identity, node) if identity is not None and node else None

    def resolve(self, anchor):
        anchor.validate()
        target = self.targets.get(anchor.identifier)
        if target is None:
            raise ValueError('The trigger anchor must be a named scenario object in this draft.')
        data = self.catalog.get(target.definition)
        names = data['node_names']
        if names.count(anchor.node) != 1:
            raise ValueError(f'{target.name}: choose an unambiguous model node from {target.definition}.')
        return target.slot, names.index(anchor.node)


def apply(document, changes, resolver, *, resource=None):
    """Validate the entire desired binding set before updating either tag."""
    patches = []
    for index, anchor, name in changes:
        try:
            binding = (*resolver.resolve(anchor), anchor.node) if anchor is not None else (-1, -1, '')
        except (ValueError, OSError, RuntimeError) as exc:
            raise ValueError(f'{name}: {exc}') from exc
        patches.append((index, binding))
    for owner in (document, resource):
        if owner is None:
            continue
        rows = owner.block(owner.tag.root(), 'trigger volumes')
        for index, (slot, node_index, node) in patches:
            row = rows[index]
            row.field('object name').set(slot)
            row.field('node name').set(node)
            row.field('runtime node index').set(node_index)


def placement_rebinds(document, before, desired):
    """Recompute derived node indices for retained triggers after tag replacement."""
    pending = {index for index, _, _ in getattr(document, '_trigger_anchor_changes', ())}
    by_slot = {slot: point for point, _, slot in before if slot >= 0 and point.unique_name and point.identifier}
    rows = document.block(document.tag.root(), 'trigger volumes')
    catalog = None
    changes = []
    for index, row in enumerate(rows):
        if index in pending or not (node := document.value(row, 'node name')):
            continue
        old = by_slot.get(document.value(row, 'object name'))
        if old is None:
            continue
        new = desired.get(old.identifier.encode())
        volume = document.value(row, 'name')
        if new is None or not new.unique_name:
            raise ValueError(f'Trigger {volume!r} uses {old.name!r}. Detach or retarget the trigger first.')
        if new.definition.casefold() != old.definition.casefold():
            catalog = catalog or Catalog(document)
            nodes = catalog.get(new.definition)['node_names']
            if nodes.count(node) != 1:
                raise ValueError(f'Trigger {volume!r} requires model node {node!r} on {old.name!r}.')
            if nodes.index(node) != document.value(row, 'runtime node index'):
                changes.append((index, Anchor(old.identifier.encode(), node), volume))
    return tuple(changes)
