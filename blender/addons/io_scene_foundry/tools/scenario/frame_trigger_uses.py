"""Find attached trigger volumes and open their existing Blender edit cages."""
from dataclasses import dataclass
import json

from . import trigger_anchors, trigger_volumes


@dataclass(frozen=True)
class Use:
    identity: str
    anchor: str
    node: str
    name: str
    kind: str
    source: str


def inspect(scene, path, root, identifier, *, saved_only=False):
    encoded = identifier.encode()
    collection, ledger = trigger_volumes.saved_ledger(scene, path)
    if collection is not None and not saved_only:
        for ob in trigger_volumes.volume_objects(scene, path):
            props = ob.nwo_trigger_box
            if props.anchor_id == encoded and props.identity:
                yield Use(props.identity, encoded, props.anchor_node, props.tag_name, props.kind, 'Blender Draft')
        return

    tags = trigger_volumes.tags
    shapes, _, revision, _, _ = tags.read_volumes(path, root, include_anchors=True)
    entries = {}
    if ledger.get('revision') == revision:
        for uid, index in ledger['entries'].items():
            if index >= 0:
                entries.setdefault(index, []).append(uid)
    for shape in shapes:
        if shape.anchor is None or shape.anchor.identifier != encoded:
            continue
        identities = entries.get(shape.index, (f'{revision}:v:{shape.index}',))
        if len(identities) == 1:
            kind = 'SECTOR' if isinstance(shape, tags.TriggerSector) else 'BOX'
            yield Use(identities[0], encoded, shape.anchor.node, shape.name, kind, 'Saved Scenario Tag')


def open_use(context, path, data):
    if context.mode != 'OBJECT':
        raise ValueError('Exit Edit Mode before opening a trigger volume.')
    use = Use(**json.loads(data))
    matches = [ob for ob in trigger_volumes.volume_objects(context.scene, path)
               if ob.nwo_trigger_box.identity == use.identity]
    if len(matches) == 1:
        ob = matches[0]
        if (ob.nwo_trigger_box.kind == use.kind and trigger_anchors.anchor_of(ob) == trigger_anchors.Anchor(use.anchor, use.node)
                and not ob.hide_viewport and not ob.hide_select and not ob.hide_get()):
            owner, _ = trigger_volumes.ledger(context.scene, path)
            return ob, owner
    raise ValueError('The trigger volume was hidden, removed or reattached. Open its attachment list again.')
