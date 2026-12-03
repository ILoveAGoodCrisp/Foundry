"""Preserve native placement data while staging Reach object edits."""
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isclose, sin, cos
from collections import Counter
from pathlib import Path

from .scenario_objects import (ObjectExport, object_types, object_fields, native_field, placement_path,
    placement_identifier, object_identifier, native_object_type, replace_objects, validate_option, validate_pose,
    write_option, write_pose)
from .scenario_resources import _fingerprint
from .scenario_markers import scenario_schema, field_name
from .scenario_node_orientations import canonical, read_node_orientations
from . import scenario_map_variant_parents as forge


def revision(document):
    root = document.tag.root()
    names = ['object names', 'editor folders']
    names += [name for spec in object_types('reach') for name in spec[:2]]
    return sha256(b''.join(_fingerprint(root.field(name)) for name in names)).hexdigest()


def read_placements(scenario, inherited_bsps=()):
    """Keep native authored settings for every supported placement category."""
    from .scenario_markers import editor_folder_name
    result = []
    root = scenario.tag.root()
    names = [str(scenario.value(row, 'name')) for row in scenario.block(root, 'object names')]
    forge_slots = {}
    for block, palette, extension, _ in object_types(scenario.game):
        # The game's current schema can include categories absent from older tags.
        if root.field(block) is None or root.field(palette) is None:
            continue
        definitions = [scenario.reference(row, 'name') for row in scenario.block(root, palette)]
        for index, row in enumerate(scenario.block(root, block)):
            type_index = scenario.value(row, 'type')
            if type_index == -1:
                continue # Sapien keeps unassigned rows; these are not object placements.
            if not 0 <= type_index < len(definitions) or definitions[type_index] is None:
                raise ValueError(f'{scenario.path}: {block}[{index}] has an invalid palette index')
            definition = definitions[type_index].RelativePathWithExtension
            name_index = scenario.value(row, 'name')
            unique_name = 0 <= name_index < len(names) and bool(names[name_index])
            name = names[name_index] if unique_name else f'{Path(definition).stem}:{index}'
            transform = placement_path(scenario.game, block)
            position = tuple(native_field(row, (*transform, 'position')).value.to_array())
            rotation = native_field(row, (*transform, 'rotation')).value
            scale = 1. if scenario.game == 'halo1' else native_field(row, ('object data', 'scale')).value or 1.
            options = {}
            for field in object_fields(scenario.game, block):
                native = native_field(row, field.path, required=False)
                if native is None:
                    continue
                value = native.value
                catalog = native.options()
                if catalog is not None:
                    value = sum(1 << bit for bit, _, enabled in catalog.flags if enabled) if catalog.is_flags else catalog.current
                elif field.kind == 'rgb_color':
                    value = tuple((value.value >> bit & 255) / 255 for bit in (16, 8, 0))
                elif field.kind == 'real_rgb_color':
                    value = (value.red, value.green, value.blue)
                elif field.kind in {'real_bounds', 'angle_bounds'}:
                    value = (value.lower, value.upper)
                elif hasattr(value, 'to_array'):
                    value = tuple(value.to_array())
                options[field.path] = value
            parent_index = -1
            mirrored = False
            folder = ''
            pose = None
            if scenario.game != 'halo1':
                owner = row.field('object data').as_struct()
                pose = read_node_orientations(owner)
                transform_flags = owner.field('transform flags')
                if transform_flags is not None:
                    mirrored = transform_flags.get_flag('mirrored')
                elif scenario.game == 'halo2':
                    mirrored = any(field.get_flag('mirrored') for field in owner.fields_all()
                        if field.type_name == 'word flags' and field.options() and any(name == 'mirrored' for _, name, _ in field.options().flags))
                if owner.field('parent id') is not None:
                    parent_index = owner.field('parent id').as_struct().field('parent object').value
                folder_field = owner.field('editor folder')
                if folder_field is not None:
                    folder = editor_folder_name(scenario, folder_field.value)
            forge_parent = None
            if scenario.game == 'reach':
                field = native_field(row, forge.PATH, required=False)
                if field is not None:
                    if field.value == -1:
                        forge_parent = ''
                    else:
                        forge_slots[len(result)] = field.value
            result.append((ObjectExport(block, name, definition, position,
                (rotation.yaw, rotation.pitch, rotation.roll), scale, unique_name, options,
                mirrored=mirrored, editor_folder=folder,
                identifier=placement_identifier(scenario.game, block, index, row),
                source_scenario=scenario.path, node_orientations=pose, map_variant_parent=forge_parent), parent_index, name_index))
    if forge_slots:
        slots = forge.named_slots((point.identifier.encode(), slot if point.unique_name else -1)
                                  for point, _, slot in result if point.identifier)
        owners = {slot: key for key, slot in slots.items()}
        for i, slot in forge_slots.items():
            point, parent, own = result[i]
            result[i] = replace(point, map_variant_parent=forge.reference(slot, owners)), parent, own
    return result



def index_fields(document, definitions, *, skip_root=()):
    schema = scenario_schema(document.game)
    def visit(row, definition, root=False):
        for spec in schema['structs'][definition]['fields']:
            name = field_name(spec.get('name'))
            if not name or root and name in skip_root:
                continue
            field = row.field(name)
            if field is None:
                continue
            kind = spec['type']
            if kind.endswith('block_index') and spec.get('definition') in definitions:
                yield field, spec['definition']
            elif kind == 'struct':
                yield from visit(field.as_struct(), spec['definition'])
            elif kind == 'block':
                for child in field.as_block():
                    yield from visit(child, schema['blocks'][spec['definition']]['struct'])
    return visit(document.tag.root(), schema['blocks'][schema['block']]['struct'], root=True)


def remap_indices(document, mappings):
    for field, definition in index_fields(document, mappings):
        if field.value in mappings[definition]:
            field.set(mappings[definition][field.value])


@dataclass(frozen=True)
class Edit:
    revision: str
    baseline: tuple
    placements: tuple
    created: tuple = ()
    devices: object = None


@dataclass(frozen=True)
class Saved:
    revision: str
    identifiers: tuple
    count: int
    baseline: tuple
    devices: object = None
    trigger_rebinds: tuple = ()


def equal(a, b):
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (float, int)) and isinstance(b, (float, int)) and isclose(a, b, rel_tol=5e-6, abs_tol=1e-5)
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(equal(a[k], b[k]) for k in a)
    if isinstance(a, (tuple, list)) and isinstance(b, (tuple, list)):
        return len(a) == len(b) and all(equal(x, y) for x, y in zip(a, b))
    return a == b


def rotation_equal(a, b):
    def basis(angles):
        # Reach placements use Rx(roll) Ry(-pitch) Rz(yaw), as does the native
        # pose writer. Rz Ry Rx incorrectly treats a vertical shipped object's
        # equivalent Blender Euler representation as a new rotation.
        yaw,pitch,roll=angles
        cy,sy,cp,sp,cr,sr=cos(yaw),sin(yaw),cos(pitch),sin(pitch),cos(roll),sin(roll)
        return (cp*cy,cr*sy-sr*sp*cy,sr*sy+cr*sp*cy,
                -cp*sy,cr*cy+sr*sp*sy,sr*cy-cr*sp*sy,-sp,-sr*cp,cr*cp)
    # Float32 matrices lose Euler precision near a vertical pitch. Compare the
    # actual axes; retain the original authored angles for equivalent poses.
    return all(abs(x-y)<=3e-5 for x,y in zip(basis(a),basis(b)))


def preserve_hidden_flags(document, point, existing):
    options = dict(point.options)
    for field in object_fields(document.game, point.block):
        if not field.kind.endswith('_flags') or field.path not in options:
            continue
        hidden = sum(1 << bit for bit, name in enumerate(field.options)
                     if name.lower().startswith(('unused', 'obsolete')))
        options[field.path] = (options[field.path] & ~hidden) | (existing.options.get(field.path, 0) & hidden)
    return replace(point, options=options)


def stage_placement_fields(document, current, existing, modified, rows):
    """Save transforms and properties without rebuilding placement slots, palettes or name aliases."""
    by_block = {}
    for key in modified:
        before, after = existing[key], current[key]
        structure = replace(after, options=before.options, position=before.position,
                            rotation=before.rotation, scale=before.scale, map_variant_parent=before.map_variant_parent)
        if before.options.keys() != after.options.keys() or not equal(before.__dict__, structure.__dict__):
            return False
        by_block.setdefault(after.block, {})[key] = (before, after)

    writes = []
    poses = []
    parent_writes = []
    if any(current[k].map_variant_parent != existing[k].map_variant_parent for k in modified):
        before_links = {k: point.map_variant_parent for k, point in existing.items()}
        forge.check_cycles(before_links, before_links | {k: current[k].map_variant_parent for k in modified})
        slots = forge.named_slots((point.identifier.encode(), slot if point.unique_name else -1)
                                  for point, _, slot in rows if point.identifier)
    for block, pending in by_block.items():
        fields = {field.path: field for field in object_fields(document.game, block)}
        type_index = native_object_type(document.game, block)
        for row in document.block(document.tag.root(), block):
            if document.value(row, 'type') == -1:
                continue
            identity = object_identifier(row)
            pair = pending.pop(identity.encode(), None) if identity is not None else None
            if pair is None:
                continue
            before, point = pair
            if before.map_variant_parent != point.map_variant_parent:
                parent_field = native_field(row, forge.PATH, required=False)
                if parent_field is None:
                    raise ValueError(f'{point.name}: this placement has no Map Variant Parent.')
                parent_writes.append((parent_field, forge.slot_for(point.map_variant_parent, slots, point.name)))
            if identity.type != type_index:
                raise ValueError(f'{point.name}: its scenario ID does not match its placement type.')
            changes = {field: not equal(getattr(before, field), getattr(point, field))
                       for field in ('position', 'rotation', 'scale')}
            if any(changes.values()):
                validate_pose(point)
                poses.append((row, point, changes))
            for path, value in point.options.items():
                if not equal(value, before.options[path]):
                    field = fields[path]
                    validate_option(document, point.name, field, value)
                    writes.append((row, point.name, field, value))
            if not pending:
                break
        if pending:
            raise ValueError(f'Could not locate all modified {block} placements.')
    for row, name, field, value in writes:
        write_option(row, name, field, value)
    for row, point, changes in poses:
        write_pose(row, document.game, point, **changes)
    for field, slot in parent_writes:
        field.set(slot)
    document.tag_has_changes = True
    return True


def stage(document, edit, expected_revision=None, *, check_trigger_anchors=True, check_frame_anchors=True,
          remap_scenery_actions=True, bound_scenery_actions=(), deferred_frame_checks=None):
    if edit is None:
        return None
    if edit.revision != (expected_revision or revision(document)):
        raise ValueError('Scenario objects changed on disk. Reload their references before saving.')
    from . import scenario_devices
    saved_devices = scenario_devices.stage(document, edit.devices)
    if edit.devices:
        import json
        groups = json.loads(edit.devices.after)
        for point in edit.placements:
            for field in object_fields('reach', point.block):
                if field.index_block != 'device groups': continue
                index = point.options.get(field.path, -1)
                if index != -1 and (not 0 <= index < len(groups) or groups[index]['deleted']):
                    raise ValueError(f'{point.name}: choose an existing device group or clear its assignment')
    rows = read_placements(document)
    names = {i: point.name for point, _, i in rows if point.unique_name}
    existing = {point.identifier.encode(): replace(point, parent_name=names.get(parent, ''))
                for point, parent, _ in rows if point.identifier is not None}
    current = {}
    added = []
    seen = set()
    for point in edit.placements:
        pose = point.node_orientations
        if pose is not None:
            point = replace(point, node_orientations=canonical(pose))
        if point.identifier is None:
            added.append(point)
        else:
            key = point.identifier.encode()
            if key in seen:
                raise ValueError(f'{point.name}: duplicate object ID. Reset the copied object’s scenario ID before saving.')
            seen.add(key)
            if key not in existing:
                if key in edit.created and key not in edit.baseline and point.identifier.source == 1:
                    added.append(point)
                    continue
                raise ValueError(f'{point.name}: its scenario object ID no longer exists in this tag. Reset the ID for a new placement.')
            if rotation_equal(point.rotation, existing[key].rotation):
                point = replace(point, rotation=existing[key].rotation)
            if not point.unique_name:
                point = replace(point, name=existing[key].name)
            point = preserve_hidden_flags(document, point, existing[key])
            if point.map_variant_parent is None:
                point = replace(point, map_variant_parent=existing[key].map_variant_parent)
            if pose is None and point.definition.replace('\\', '/').casefold() == existing[key].definition.replace('\\', '/').casefold():
                point = replace(point, node_orientations=existing[key].node_orientations)
            point = replace(point, source_scenario=existing[key].source_scenario)
            current[key] = point
    if set(edit.baseline) - existing.keys():
        raise ValueError('The scenario object baseline no longer matches this tag')
    deleted = set(edit.baseline) - current.keys()
    modified = {key for key, point in current.items() if not equal(point.__dict__, existing[key].__dict__)}
    changed = len(deleted) + len(added) + len(modified)
    from . import scenario_attachments
    desired = {key: current.get(key, point) for key, point in existing.items() if key not in deleted}
    new_keys = set()
    for i, point in enumerate(added):
        key = point.identifier.encode() if point.identifier else f'new:{i}'
        desired[key] = point; new_keys.add(key)
    affected = scenario_attachments.descendants(existing, desired, modified | deleted | new_keys)
    scenario_attachments.validate(existing, desired, affected, document)
    if not changed:
        return Saved(revision(document), tuple(p.identifier for p in edit.placements),
                     saved_devices.count if saved_devices else 0, tuple(current), saved_devices)
    if check_frame_anchors:
        from . import scenario_frame_users
        frame_changes = scenario_frame_users.changed_anchors(
            {key: existing[key] for key in deleted | modified}, desired)
        if frame_changes:
            if deferred_frame_checks is None:
                scenario_frame_users.check_saved(document, frame_changes)
            else:
                deferred_frame_checks.append((document, frame_changes))
    trigger_rebinds = ()
    if check_trigger_anchors:
        from .scenario_trigger_anchors import placement_rebinds
        trigger_rebinds = placement_rebinds(document, rows, desired)
    if remap_scenery_actions:
        from . import scenario_performance_scenery as scenery
        scenery.remap(document, scenery.changes(scenery.placements(existing), scenery.placements(desired)),
                      bound=bound_scenery_actions)
    blocks = {current[key].block for key in modified} | {existing[key].block for key in deleted} | {p.block for p in added}
    counts = Counter(p.identifier.key for p, _, _ in rows if p.block in blocks and p.identifier is not None)
    if any(count > 1 for count in counts.values()):
        raise ValueError('A changed object category contains duplicate native object IDs. Repair its IDs before saving placements.')
    if not added and not deleted and stage_placement_fields(document, current, existing, modified, rows):
        return Saved(revision(document), tuple(p.identifier for p in edit.placements),
                     changed + (saved_devices.count if saved_devices else 0), tuple(current), saved_devices, trigger_rebinds)
    output = [current.get(key, point) for key, point in existing.items() if key not in deleted and point.block in blocks] + added
    root = document.tag.root()
    # Rename in place, preserving indices used by scripts and attachments.
    for point, _, index in rows:
        newer = current.get(point.identifier.encode()) if point.identifier is not None else None
        if newer is not None and point.unique_name and newer.unique_name and newer.name != point.name:
            document._set_value(document.block(root, 'object names')[index], 'name', newer.name)
    old_rows = {block: [(object_identifier(row), document.value(row, 'type'))
                        for row in document.block(root, block)] for block in blocks}
    preserve_transforms={point.identifier.key for identity,point in existing.items()
                         if identity in current and equal(point.position,current[identity].position)
                         and rotation_equal(point.rotation,current[identity].rotation)
                         and equal(point.scale,current[identity].scale)}
    clear_poses = {existing[key].identifier.key for key in modified
                   if existing[key].node_orientations is not None and current[key].node_orientations is None}
    ids = replace_objects(document, output, blocks, preserve_existing=True, preserve_transforms=preserve_transforms,
                          clear_node_poses=clear_poses)
    mappings = {}
    for block, before in old_rows.items():
        after = {object_identifier(row).key: i for i, row in enumerate(document.block(root, block))
                 if object_identifier(row) is not None and document.value(row, 'type') != -1}
        unassigned = iter(i for i, row in enumerate(document.block(root, block))
                          if document.value(row, 'type') == -1 or object_identifier(row) is None)
        mappings[next(f['definition'] for f in scenario_schema('reach')['structs'][scenario_schema('reach')['blocks'][scenario_schema('reach')['block']]['struct']]['fields']
                      if field_name(f.get('name')) == block)] = {
            i: next(unassigned) if type_ == -1 or identity is None else after.get(identity.key, -1)
            for i, (identity, type_) in enumerate(before)}
    remap_indices(document, mappings)
    by_key = {p.identifier.encode(): identity for p, identity in zip(output, ids) if p.identifier is not None}
    new_ids = iter(identity for p, identity in zip(output, ids) if p.identifier is None)
    bound = tuple(by_key.get(p.identifier.encode(), p.identifier) if p.identifier is not None else next(new_ids) for p in edit.placements)
    return Saved(revision(document), bound, changed + (saved_devices.count if saved_devices else 0),
                 tuple(identity.encode() for identity in bound), saved_devices, trigger_rebinds)
