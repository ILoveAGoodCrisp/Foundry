"""Read Reach trigger volumes and patch authored geometry without moving rows."""
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isclose, isfinite
from pathlib import Path
import struct

from .backend import TagDocument, read_only_tags
from .scenario import ScenarioDocument
from .scenario_markers import block_definition, editor_folder_table, folder_chain
from .scenario_resources import _fingerprint, _references
from . import scenario_sectors, scenario_trigger_behaviour as behaviour
from . import scenario_trigger_anchors as anchors
from . import scenario_volume_templates as templates


BLOCK = 'trigger volumes'
BOX = 'bounding box'
SECTOR = 'sector'
TriggerSector = scenario_sectors.TriggerSector
COLLISION = 'scenario trigger volumes mopp code'
TRANSFORM_FIELDS = ('position', 'forward', 'up', 'extents')


@dataclass(frozen=True)
class TriggerBox:
    index: int
    name: str
    position: tuple
    forward: tuple
    up: tuple
    extents: tuple
    anchor: anchors.Anchor | None = None
    template: templates.Template | None = None
    folder: tuple | None = None


def fingerprint(path):
    with Path(path).open('rb') as stream:
        digest = sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
        return digest.hexdigest()


def scenario_path(path, tags_root):
    root = Path(tags_root).resolve()
    path = (root / path).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != '.scenario':
        raise ValueError('Choose a .scenario tag inside the current project tags folder')
    return path


def trigger_resource(document):
    """Resolve the single Reach split tag that mirrors the trigger row indices."""
    references = [(ref, per_bsp) for ref, per_bsp in _references(document, existing_only=False)
                  if ref.Extension == 'scenario_trigger_volumes_resource']
    if not references:
        return None, ''
    if len(references) != 1 or references[0][1]:
        raise ValueError('This scenario partitions its trigger volumes across resources.')
    reference = references[0][0]
    path = (document.tags_root / reference.RelativePathWithExtension).resolve()
    if not path.is_relative_to(document.tags_root):
        raise ValueError('The trigger resource must be inside the current project tags folder.')
    stamp = fingerprint(path)
    resource = TagDocument(reference, tags_root=document.tags_root, game=document.game, must_exist=True)
    if fingerprint(path) != stamp:
        raise ValueError('The trigger resource changed while reading. Try again.')
    return resource, stamp


def volume_revision(document, resource):
    # Let unrelated authoring (including AI) and native MOPP regeneration
    # coexist with pending box edits. Disk files are still checked at commit.
    documents = (document, resource) if resource is not None else (document,)
    return 'vol1:' + ':'.join(_fingerprint(d.tag.root().field(BLOCK)).hex() for d in documents)


def verify_resource(document, resource):
    if resource is None:
        return
    from .scenario_trigger_resource_merge import attachments

    main = document.block(document.tag.root(), BLOCK)
    split = resource.block(resource.tag.root(), BLOCK)
    name_slots = attachments(document, document.tag.root(), resource.tag.root())
    # Keep split-local names, editor folders and other metadata. Verify the
    # identity and geometry of each row before mirroring any indexed edit.
    if (len(main) != len(split) or any(
            document.value(a, 'name') != resource.value(b, 'name')
            or document.value(a, 'type') != resource.value(b, 'type')
            or selector(document, a) != (name_slots[resource.value(b, 'object name')], resource.value(b, 'node name'))
            or (document.value(a, 'type') in {BOX, SECTOR} and read_volume(document, a, i) != read_volume(resource, b, i))
            for i, (a, b) in enumerate(zip(main, split)))):
        raise ValueError('The scenario and its trigger resource differ. Merge Trigger Volumes in Scenario Resources.')


def is_world_box(document, row):
    return (document.value(row, 'type') == BOX and document.value(row, 'object name') == -1
            and not document.value(row, 'node name'))


def is_world_volume(document, row):
    return (document.value(row, 'type') in {BOX, SECTOR} and document.value(row, 'object name') == -1
            and not document.value(row, 'node name'))


def selector(document, row):
    return document.value(row, 'object name'), document.value(row, 'node name')


def editable(document, row, resolver):
    return (is_world_volume(document, row) or (resolver is not None and document.value(row, 'type') in {BOX, SECTOR}
            and resolver.anchor(*selector(document, row)) is not None))


def read_volume(document, row, index, resolver=None):
    volume = scenario_sectors.read(document, row, index) if document.value(row, 'type') == SECTOR else read_box(document, row, index)
    return replace(volume, anchor=resolver.anchor(*selector(document, row))) if resolver is not None else volume


def read_box(document, row, index):
    values = [tuple(document.value(row, name).to_array()) for name in ('position', 'forward', 'up', 'extents')]
    return TriggerBox(index, document.value(row, 'name'), *values)


def read_volumes(path, tags_root, *, include_anchors=False, include_folders=False):
    path = scenario_path(path, tags_root)
    main_stamp = fingerprint(path)
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as document:
        restriction = ''
        resource = None
        try:
            resource, _ = trigger_resource(document)
            verify_resource(document, resource)
        except (OSError, ValueError, RuntimeError) as exc:
            restriction = str(exc)
        rows = document.block(document.tag.root(), BLOCK)
        resolver = anchors.Resolver.from_document(document) if include_anchors else None
        boxes = tuple(read_volume(document, row, i, resolver) for i, row in enumerate(rows)
                      if editable(document, row, resolver))
        if include_folders:
            folders = editor_folder_table(document)
            def with_folder(shape):
                try:
                    return replace(shape, folder=templates.saved_folder(folders, rows[shape.index]))
                except ValueError:
                    return shape
            boxes = tuple(with_folder(shape) for shape in boxes)
        names = frozenset(document.value(row, 'name').casefold() for row in rows)
        if fingerprint(path) != main_stamp:
            raise ValueError('The scenario changed while reading its trigger volumes. Try again.')
        return boxes, names, volume_revision(document, resource), restriction, len(rows) - len(boxes)


def read_boxes(path, tags_root):
    volumes, names, baseline, restriction, skipped = read_volumes(path, tags_root)
    boxes = tuple(v for v in volumes if isinstance(v, TriggerBox))
    return boxes, names, baseline, restriction, skipped + len(volumes) - len(boxes)


def validate(box):
    if box.anchor is not None:
        box.anchor.validate()
    if isinstance(box, TriggerSector):
        return scenario_sectors.validate(box)
    for values in (box.position, box.forward, box.up, box.extents):
        try:
            rounded = struct.unpack('<3f', struct.pack('<3f', *values))
        except (OverflowError, struct.error) as exc:
            raise ValueError(f'{box.name}: transform is outside the supported range') from exc
        if not all(map(isfinite, rounded)):
            raise ValueError(f'{box.name}: transform must be finite')
    if min(rounded) <= 0:
        raise ValueError(f'{box.name}: box size must be positive on all axes')
    if (any(abs(sum(x*x for x in axis) - 1) > 1e-4 for axis in (box.forward, box.up))
            or abs(sum(f*u for f, u in zip(box.forward, box.up))) > 1e-4):
        raise ValueError(f'{box.name}: box axes must be perpendicular unit vectors')


def apply_boxes(path, tags_root, baseline, boxes):
    """Append new boxes and edit existing rows without changing native indices."""
    from .scenario_edits import save
    return save(path, tags_root, boxes=boxes, box_revision=baseline).boxes


def stage_boxes(document, resource, baseline, boxes, removed=(), *, defer_sources=False, defer_anchors=False,
                live_anchors=None):
    if volume_revision(document, resource) != baseline:
        raise ValueError('The trigger volumes changed on disk. Re-import them before saving edits.')
    verify_resource(document, resource)
    rows = document.block(document.tag.root(), BLOCK)
    boxes = tuple(boxes)
    removed = set(removed)
    has_anchors = any(box.anchor is not None for box in boxes) or any(slot >= 0 and node for slot, node in
                      (selector(document, row) for row in rows))
    resolver = anchors.Resolver.from_document(document) if has_anchors else None
    if any(not isinstance(i, int) or not 0 <= i < len(rows) or not editable(document, rows[i], resolver) for i in removed):
        raise ValueError('A deleted trigger volume no longer matches its original row')
    old_names = [document.value(row, 'name') for row in rows]
    zone_names = behaviour.zones(document)
    # Behaviour volumes may legitimately share a name (m70's kill_soft boxes).
    # Unchanged imported names are preserved, including legacy spellings.
    indices = set()
    updates = []
    bindings = []
    folder_updates = {}
    folders = editor_folder_table(document) if any(box.folder is not None for box in boxes) else ()
    new_count = 0
    invalidate_collision = bool(removed)
    for box in boxes:
        if box.index in removed:
            raise ValueError('A trigger volume cannot be edited and deleted together')
        validate(box)
        if box.folder is not None:
            slot = templates.folder_slot(box.folder)
            prior = document.value(rows[box.index], 'editor folder') if 0 <= box.index < len(rows) else -1
            if prior == 0 and not folders:
                prior = -1
            if slot != prior:
                if not -1 <= slot <= 32767 or folder_chain(folders, slot) != box.folder:
                    raise ValueError('The selected trigger editor folder changed. Choose its current folder.')
                folder_updates[len(updates)] = box.folder
        if isinstance(box, TriggerSector):
            box = scenario_sectors.counterclockwise(box)
        if box.index == -1:
            behaviour.validate(box.name, zone_names)
            new_count += 1
            invalidate_collision = True
            updates.append((box, True))
            bindings.append(box.anchor is not None)
            continue
        if box.index in indices:
            raise ValueError(f'{box.name}: multiple Blender objects refer to the same volume. Use Duplicate Trigger Volume to make a copy.')
        indices.add(box.index)
        if not 0 <= box.index < len(rows) or not editable(document, rows[box.index], resolver):
            raise ValueError(f'{box.name}: the original trigger volume could not be found')
        original = read_volume(document, rows[box.index], box.index, resolver)
        if type(original) is not type(box):
            raise ValueError(f'{box.name}: changing a trigger volume’s type is unavailable.')
        if original.name != box.name:
            behaviour.validate(box.name, zone_names)
        geometry_changed = (scenario_sectors.changed(box, original) if isinstance(box, TriggerSector) else
                            any(not isclose(a, b, rel_tol=5e-7,
                                abs_tol=max(1e-5, max(original.extents) * 2e-7) if field == 'position' else 1e-5)
                                for field in TRANSFORM_FIELDS
                                for a, b in zip(getattr(box, field), getattr(original, field))))
        rebind = original.anchor != box.anchor
        invalidate_collision |= geometry_changed or rebind
        bindings.append(rebind or (live_anchors is not None and box.anchor is not None))
        if not geometry_changed:
            box = replace(original, name=box.name, anchor=box.anchor)
        updates.append((box, geometry_changed or original.name != box.name or rebind))
    if len(rows) + new_count - len(removed) > block_definition(document.game, BLOCK)['max_count']:
        raise ValueError('The scenario has reached its trigger volume limit')

    changed = sum(dirty or ordinal in folder_updates for ordinal, (_, dirty) in enumerate(updates)) + len(removed)
    if not changed and not any(bindings):
        return tuple(box.index for box, _ in updates), baseline, 0
    if folder_updates and resource is not None:
        from .scenario_trigger_resource_merge import guard_paired_save
        guard_paired_save(document, document.tag.root(), resource.tag.root(), {BLOCK})
        templates.verify_split_folders(document, resource)
    main_slots = {i: templates.folder_slot(folder) for i, folder in folder_updates.items()}
    split_slots = {i: templates.split_folder(resource, folder) for i, folder in folder_updates.items()} if resource is not None else {}
    if folder_updates and not removed and not any(dirty for _, dirty in updates) and not any(bindings):
        if resource is not None:
            patch_boxes(resource, updates, invalidate_collision=False, resource=True, folder_slots=split_slots)
        saved = patch_boxes(document, updates, invalidate_collision=False, folder_slots=main_slots)
        return saved, volume_revision(document, resource), changed
    desired_names = {i: n for i, n in enumerate(old_names) if i not in removed}
    desired_names.update((box.index, box.name) for box, _ in updates if box.index >= 0)
    final_names = list(desired_names.values()) + [box.name for box, _ in updates if box.index == -1]
    for box, dirty in updates:
        if dirty and (box.index == -1 or old_names[box.index] != box.name) and (
                box.index >= 0 or behaviour.parse(box.name).kind == 'SCRIPT'):
            if sum(n.casefold() == box.name.casefold() for n in final_names) > 1:
                raise ValueError(f'{box.name}: trigger volume name already exists')
    if defer_sources:document._trigger_renames = (old_names, desired_names)
    else:behaviour.stage_names(document, old_names, desired_names)
    if resource is not None:
        patch_boxes(resource, updates, invalidate_collision=invalidate_collision, resource=True, folder_slots=split_slots)
    saved = patch_boxes(document, updates, invalidate_collision=invalidate_collision, folder_slots=main_slots)
    if removed:
        mapping = {i: -1 if i in removed else i - sum(j < i for j in removed) for i in range(len(rows))}
        for owner in (document, resource):
            if owner is None: continue
            remap_references(owner, mapping)
            target = owner.block(owner.tag.root(), BLOCK)
            for i in sorted(removed, reverse=True): target.delete(i)
        saved = tuple(mapping[i] for i in saved)
    changes = tuple((index, box.anchor, box.name) for index, (box, _), bind in zip(saved, updates, bindings) if bind)
    if defer_anchors:
        document._trigger_anchor_changes = changes
    else:
        anchors.apply(document, changes, live_anchors or resolver, resource=resource)
    behaviour.rebuild(document)
    if resource is not None:
        # These selectors refer to the main scenario's rebuilt kill table.
        # Mirror them before taking the saved revision, since resource saving
        # also synchronizes this derived field from the scenario.
        for main, split in zip(document.block(document.tag.root(), BLOCK), resource.block(resource.tag.root(), BLOCK)):
            split.field('kill trigger volume').set(document.value(main, 'kill trigger volume'))
    return saved, volume_revision(document, resource), changed


def remap_references(document, mapping, *, removed_names=None, skip_blocks=()):
    """Retarget indexed selectors and compiled literals, without compiling scripts."""
    from .scenario_markers import scenario_schema, field_name
    schema = scenario_schema('reach')
    def target(index, consumer):
        if index >= 0 and index not in mapping:
            raise ValueError(f'{consumer} refers to a trigger volume outside the scenario.')
        moved = mapping.get(index, index)
        if removed_names is not None and index >= 0 and moved == -1:
            raise ValueError(f'{consumer} still uses trigger {removed_names[index]!r}.')
        return moved

    def visit(row, definition, owner=None):
        for spec in schema['structs'][definition]['fields']:
            name = field_name(spec.get('name'))
            f = row.field(name) if name else None
            if f is None: continue
            if owner is None and name in skip_blocks:
                continue
            top = owner or name
            kind = spec['type']
            if kind.endswith('block_index') and spec.get('definition') == 'scenario_trigger_volume_block':
                moved = target(f.value, f'{top.capitalize()} ({name})')
                if f.value != moved:
                    f.set(moved)
            elif kind == 'struct': visit(f.as_struct(), spec['definition'], top)
            elif kind == 'block':
                for child in f.as_block(): visit(child, schema['blocks'][spec['definition']]['struct'], top)
    # Split trigger resources have their own root schema; only the scenario
    # owns external selectors and compiled expressions.
    if document.system_path.suffix == '.scenario':
        visit(document.tag.root(), schema['blocks'][schema['block']]['struct'])
        for row in document.block(document.tag.root(), 'hs syntax datums'):
            flags = document.value(row, 'flags')
            if document.value(row, 'type') != 13 or not flags & 1 or flags & (4 | 16): continue
            f = row.field('data'); raw = f.value & 0xffffffff
            index = struct.unpack('<h', struct.pack('<H', raw & 0xffff))[0]
            moved = target(index, 'A compiled trigger literal')
            if index != moved:
                result = (raw & 0xffff0000) | (moved & 0xffff)
                f.set(result if result < 0x80000000 else result-0x100000000)


def patch_boxes(document, updates, *, invalidate_collision, resource=False, folder_slots=None):
    saved = []
    for ordinal, (box, changed) in enumerate(updates):
        index = box.index
        if index == -1:
            index = document.block(document.tag.root(), BLOCK).add()
            row = document.block(document.tag.root(), BLOCK)[index]
            for name, value in (('type', SECTOR if isinstance(box, TriggerSector) else BOX), ('name', box.name), ('object name', -1),
                                ('kill trigger volume', -1), ('editor folder', -1)):
                document.required_field(row, name).set(value)
            if box.template:
                metadata = box.template.resource if resource else box.template.main
                if metadata is None:
                    raise ValueError('The trigger resource changed since duplication. Re-import the source volume.')
                templates.seed(document, row, metadata, inherit_folder=box.folder is None)
        if folder_slots and ordinal in folder_slots:
            document.block(document.tag.root(), BLOCK)[index].field('editor folder').set(folder_slots[ordinal])
        if changed:
            row = document.block(document.tag.root(), BLOCK)[index]
            document.required_field(row, 'name').set(box.name)
            if isinstance(box, TriggerSector):
                scenario_sectors.patch(document, row, box)
            else:
                for name in TRANSFORM_FIELDS:
                    field = document.required_field(row, name)
                    field.set(type(field.value)(*getattr(box, name)))
        saved.append(index)
    if invalidate_collision:
        # Reach regenerates the collision cache from the authored shapes.
        # A name or behaviour change only rebuilds the separate selectors.
        document.block(document.tag.root(), COLLISION).clear()
    return tuple(saved)
