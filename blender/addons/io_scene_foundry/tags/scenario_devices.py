"""Stable device-group identities shared by live editing and tag saving."""
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import math

from .scenario_ai import block, value
from .scenario_markers import editor_folder_table, folder_chain
from .scenario_resources import _fingerprint
from .scenario_objects import object_fields


def encode(rows):
    return json.dumps(rows, sort_keys=True, separators=(',', ':'))


def revision(document):
    return sha256(_fingerprint(document.tag.root().field('device groups'))).hexdigest()


def snapshot(document):
    groups = [dict(key=f'group:{i}', native=i, name=value(row, 'name'),
                 initial=value(row, 'initial value'),
                 flags=sum(1 << bit for bit, _, on in row.field('flags').options().flags if on),
                 folder=value(row, 'editor folder'), deleted=not bool(value(row, 'name')))
            for i, row in enumerate(block(document.tag.root(), 'device groups'))]
    if any(group['folder'] >= 0 and not group['deleted'] for group in groups):
        folders = editor_folder_table(document)
        for group in groups:
            if group['folder'] >= 0 and not group['deleted']:
                try:
                    group['folder_path'] = encode(folder_chain(folders, group['folder']))
                except ValueError:
                    # Keep malformed inherited indices intact until explicitly reassigned.
                    pass
    return groups


def folder_changed(row, previous):
    return previous is None or previous['deleted'] or row['folder'] != previous['folder'] or (
        bool(row.get('folder_path')) and row.get('folder_path') != previous.get('folder_path'))


@dataclass(frozen=True)
class Edit:
    revision: str
    before: str
    after: str


@dataclass(frozen=True)
class Saved:
    revision: str
    data: str
    count: int


def validate(before, after):
    old = {row['key']: row for row in before}
    if len(after) > 128: raise ValueError('Reach supports at most 128 scenario device groups')
    keys = set()
    if [row['key'] for row in after[:len(before)]] != [row['key'] for row in before]:
        raise ValueError('Device group slots cannot be reordered; delete groups using their authoring controls')
    for row in after:
        name = row['name']
        if row['key'] in keys: raise ValueError('Duplicate device-group identity')
        keys.add(row['key'])
        # Preserve unedited shipped names, including empty reserved entries.
        if not row['deleted'] and (row['key'] not in old or name != old[row['key']]['name']):
            if not name or not name.isascii() or len(name.encode('ascii')) > 31 or any(c in name for c in '\0\r\n"'):
                raise ValueError('Device group names require 1–31 ASCII characters without quotes')
            if sum(not r['deleted'] and r['name'].casefold() == name.casefold() for r in after) != 1:
                raise ValueError('Use a unique device group name')
        if not math.isfinite(row['initial']) or not 0 <= row['initial'] <= 1:
            raise ValueError('Device-group initial values must be between 0 and 1')
        if row['key'] in old:
            if row['native'] != old[row['key']]['native']:
                raise ValueError('Device group identity changed; reload its references')
        elif row['native'] != -1:
            raise ValueError('New device groups cannot reuse an existing tag identity')


def stage(document, edit):
    if edit is None: return None
    if revision(document) != edit.revision:
        raise ValueError('Device groups changed on disk; reload their references before saving')
    before, after = json.loads(edit.before), json.loads(edit.after)
    validate(before, after)
    rows = block(document.tag.root(), 'device groups')
    if sorted(row['native'] for row in before) != list(range(len(rows))):
        raise ValueError('The device-group baseline does not match the tag')
    old = {row['key']: row for row in before}
    count = sum(row['key'] not in old or row != old[row['key']] for row in after)
    if count:
        assignments = [row for row in after if not row['deleted'] and folder_changed(row, old.get(row['key']))]
        folders = editor_folder_table(document) if any(row['folder'] != -1 for row in assignments) else ()
        for row in assignments:
            slot = row['folder']
            if not isinstance(slot, int) or not -1 <= slot <= 32767:
                raise ValueError('Invalid device group editor folder. Choose a saved folder.')
            if slot >= 0:
                current = encode(folder_chain(folders, slot))
                if row.get('folder_path') and current != row['folder_path']:
                    raise ValueError('The selected device group editor folder changed on disk. Choose its current folder.')
        retired = {i for i, (previous, row) in enumerate(zip(before, after)) if row['deleted'] and not previous['deleted']}
        guard_linked_lights(document, tuple(row['name'] for row in before), retired=retired)
        copies = {row['key']: rows.snapshot(row['native']) for row in before}
        rows.clear()
        for row in after:
            i = rows.paste(len(rows), copies[row['key']]) if row['key'] in copies else rows.add()
            native = rows[i]
            if row['deleted']: row = dict(row, name='', initial=0., flags=0, folder=-1)
            for field, key in (('name','name'), ('initial value','initial'), ('flags','flags'), ('editor folder','folder')):
                if field == 'flags':
                    for bit, name, _ in native.field(field).options().flags:
                        native.field(field).set_flag(name, bool(row[key] & (1 << bit)))
                else: native.field(field).set(row[key])
        from .scenario_object_edits import remap_indices
        target = {row['key']: i for i, row in enumerate(after) if not row['deleted']}
        remap_indices(document, {'device_group_block': {row['native']: target.get(row['key'], -1) for row in before}})
    # Keep deleted slots on disk too: compiled script constants must never
    # silently refer to a different group. New groups append; undo restores.
    saved = [dict(row, native=i) for i, row in enumerate(after)]
    return Saved(revision(document), encode(saved), count)


def guard_linked_lights(document, primary_names, *, retired=(), loaded_groups=None):
    from .scenario_resource_layout import linked_object_resource
    from .scenario_object_resource_merge import light_group_labels, light_group_references

    lights = linked_object_resource(document, 'LIGHTS')
    if lights is None:
        return
    resource = lights.root()
    used = {i for _, i in light_group_references(document, resource) if i >= 0}
    if not used:
        return
    if used.intersection(retired):
        raise ValueError('A split light uses a retired device group. Merge Light Volumes before deleting the group.')
    if loaded_groups is None:
        devices = linked_object_resource(document, 'DEVICES')
        if devices is None:
            return
        loaded_groups = devices.root()
    labels = light_group_labels(document, resource, loaded_groups)
    if any(i >= len(primary_names) or primary_names[i].casefold() != labels[i] for i in used):
        raise ValueError('Merge Light Volumes and Devices before changing their shared device groups.')


def project(point, source, target):
    """Translate a placement's group references by stable key, never row number."""
    options = point.options.copy()
    for field in object_fields('reach', point.block):
        if field.index_block != 'device groups': continue
        index = options.get(field.path, -1)
        if index == -1: continue
        if not 0 <= index < len(source): raise ValueError(f'{point.name}: invalid device group')
        if source[index] not in target: raise ValueError(f'{point.name}: its device group was deleted')
        options[field.path] = target.index(source[index])
    return replace(point, options=options)
