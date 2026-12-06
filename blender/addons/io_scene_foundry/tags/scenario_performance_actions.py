"""Read Reach Thespian action definitions and their graph participant entries."""
from dataclasses import dataclass
from pathlib import Path

from .ai import AIUnitDocument
from .animation_graph import sync_action_entries
from .backend import TagDocument, read_only_tags
from .model import ModelDocument
from .object import ObjectDocument
from .scenario_structure_inspection import dependency_path


ACTION = 'sync action name'
STANCE = 'stance name'
BLOCKS = {'Sync Actions', 'Scenery Sync Actions'}


@dataclass(frozen=True)
class Action:
    name: str
    stance: str
    weapon_class: str


@dataclass(frozen=True)
class Participant:
    unit: str
    flags: frozenset[str]


@dataclass(frozen=True)
class ActionDefinition:
    action: Action
    participants: tuple[Participant, ...]


def relative_path(asset):
    return str(getattr(asset, 'RelativePathWithExtension', asset)).replace('\\', '/')


def tag_options(root):
    return dict(tags_root=root, game='reach', must_exist=True, allow_linked_read=True)


def character_unit(asset, root):
    if Path(relative_path(asset)).suffix.casefold() != '.character':
        return asset
    with read_only_tags(), AIUnitDocument(asset, **tag_options(root)) as character:
        return character.resolve_import().unit


def participants(doc, row, unit):
    for record in doc.block(row, 'same type participants'):
        flags = frozenset(doc.value(record, 'flags') or ())
        if 'Disabled' not in flags:
            yield Participant(unit, flags)
    for record in doc.block(row, 'other participants'):
        flags = frozenset(doc.value(record, 'flags') or ())
        if 'Disabled' not in flags:
            reference = doc.reference(record, 'object type', skip_unsupported=True)
            yield Participant(relative_path(reference) if reference else '', flags)


def definitions(asset, root):
    """Read authored action entries from the graph and its parents."""
    reference = character_unit(asset, root)
    unit = relative_path(reference)
    options = tag_options(root)
    records, visited = [], set()
    with read_only_tags():
        with ObjectDocument(reference, **options) as obj:
            model = obj.reference_model.Path
        if model is None:
            return ()
        with ModelDocument(model, **options) as doc:
            graph = doc.reference_animation.Path
        while graph is not None:
            file = dependency_path(root, graph.RelativePathWithExtension)
            if file in visited:
                raise ValueError(f'Circular animation graph reference at {file.name}.')
            visited.add(file)
            with TagDocument(graph, **options) as doc:
                for mode, weapon, _, row in sync_action_entries(doc):
                    name = doc.value(row, 'name')
                    if name:
                        action = Action(name, doc.value(mode, 'label') or '', doc.value(weapon, 'label') or 'any')
                        records.append(ActionDefinition(action, tuple(participants(doc, row, unit))))
                tag = doc.tag.root()
                field = tag.field('definitions') or tag.field('resources')
                layout = field.as_struct() if field is not None else None
                graph = (doc.reference(layout, 'parent animation graph')
                         if layout is not None and layout.field('parent animation graph') is not None else None)
    return tuple(records)


def graph_actions(asset, root):
    actions = {record.action for record in definitions(asset, root)}
    return tuple(sorted(actions, key=lambda entry: (entry.name.casefold(), entry.name, entry.stance, entry.weapon_class)))
