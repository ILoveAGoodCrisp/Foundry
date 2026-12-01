"""Persistent H3/ODST environment identities, owned by Blender objects.

Keep ownership on the scene: Blender remaps even self-referencing object
properties when duplicating an object. A scene entry continues to point to the
original, so a duplicate acquires a new identity without changing the original.
"""
from uuid import uuid4

import bpy

from .exceptions import ExportCancelled


def remember(ob, identifier, scene=None):
    if identifier is None or identifier == -1:
        return
    identifier = int(identifier)
    if not -0x80000000 <= identifier < 0x80000000:
        raise ValueError(f'{ob.name}: environment object ID is outside the signed 32-bit range')
    entries = (scene or bpy.context.scene).nwo.environment_object_ids
    entry = next((entry for entry in entries if entry.object == ob), None)
    if entry is None:
        entry = entries.add()
        entry.object = ob
    entry.identifier = identifier


def allocate(objects, scene=None):
    """Return unique IDs for one BSP, assigning new IDs only to unowned objects."""
    objects = list(objects)
    if not objects:
        return {}
    wanted = set(objects)
    if len(wanted) != len(objects):
        raise ExportCancelled('An environment marker is instanced more than once in the same BSP; '
                              'make the instances real so each placement can own its ID')
    result = {}
    for owner in bpy.data.scenes:
        for entry in owner.nwo.environment_object_ids:
            ob = entry.object
            if ob not in wanted:
                continue
            if ob in result and result[ob] != entry.identifier:
                raise ExportCancelled(f'{ob.name}: conflicting environment object IDs in scene records')
            result[ob] = entry.identifier
    used = {}
    for ob, identifier in result.items():
        if identifier in used and used[identifier] != ob:
            raise ExportCancelled(f'{ob.name} and {used[identifier].name}: duplicate imported environment '
                                  f'object ID {identifier} in the same BSP')
        used[identifier] = ob
    # Validate imported identities before assigning any new ones. A failed
    # preflight must not transfer an existing identity to a duplicate.
    for ob in objects:
        if ob in result:
            continue
        identifier = -1
        while identifier == -1 or identifier in used:
            identifier = (uuid4().int & 0xffffffff) - 0x80000000
        remember(ob, identifier, scene)
        used[identifier] = ob
        result[ob] = identifier
    return result
