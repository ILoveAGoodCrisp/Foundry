"""Stable scenario device-group slots and guarded runtime default updates."""
from copy import deepcopy
import json
import struct

from . import sapien_ai_tree as tree, sapien_sync_native as native
from .sapien_authoring import editor_folder_guards
from .sapien_objective_tree import PendingEdit
from ..tags import scenario_devices as tags
from ..tags.scenario_ai import block
from ..tags.scenario_markers import editor_folder_table


GROUP_LAYOUT_CHANGED = 'Loaded device groups differ from the scenario; merge the device resource and reopen Live View'


def settings(row):
    return {k: v for k, v in row.items() if k not in ('native', 'folder_path')}


class Groups:
    def __init__(self, owner):
        self.owner = owner
        rows = tags.snapshot(owner.document)
        self.values = {row['key']: row for row in rows if not row['deleted']}
        self.slots = {row['key']: row['native'] for row in rows}
        self.source = [row['key'] if not row['deleted'] else None for row in rows]
        self.bound = False
        owner.nodes['device groups'], _ = owner.read_block('device groups')
        nodes = owner.nodes['device groups']
        saved = block(owner.document.tag.root(), 'device groups')
        self.matches_authored = (len(nodes) == len(rows) and
                                 all(node.raw[:40] == row.raw[:40] for node, row in zip(nodes, saved)))
        self.initial_revision = tags.revision(owner.document)
        self.initial_rows = rows

    @property
    def projection(self):
        return tuple(self.slots.get(key, -1) for key in self.source)

    def prepare(self, edit, document, deadline):
        if edit and not self.bound:
            if edit.revision != tags.revision(self.owner.document):
                raise PendingEdit('Device groups changed before live binding; reload Live View')
            before = json.loads(edit.before)
            aliases = {f"group:{row['native']}": row['key'] for row in before}
            self.slots = {aliases.get(key, key): index for key, index in self.slots.items()}
            self.values = {aliases.get(key, key): dict(row, key=aliases.get(key, key)) for key, row in self.values.items()}
            self.source = [aliases.get(key, key) for key in self.source]
            self.bound = True
        return Plan(self, edit, document, deadline)


class Plan:
    def __init__(self, groups, edit, document, deadline):
        self.groups = groups
        o = groups.owner
        rows = json.loads(edit.after) if edit else tags.snapshot(document)
        self.source = [row['key'] if not row['deleted'] else None for row in rows]
        self.values = {row['key']: row for row in rows if not row['deleted']}
        self.slots = groups.slots.copy()
        self.nodes = deepcopy(o.nodes['device groups'])
        self.changed = {key for key in self.values.keys() | groups.values.keys()
                        if key not in self.values or key not in groups.values
                        or settings(self.values[key]) != settings(groups.values[key])
                        or tags.folder_changed(self.values[key], groups.values[key])}
        if self.changed and not groups.matches_authored:
            raise PendingEdit(GROUP_LAYOUT_CHANGED)
        self.guards, self.runtime = [], []
        assigned = {row['folder'] for key in self.changed if (row := self.values.get(key))
                    and row['folder'] >= 0 and tags.folder_changed(row, groups.values.get(key))}
        if assigned:
            self.guards.extend(editor_folder_guards(o, document, editor_folder_table(document), assigned))
        for key in self.values:
            if key not in self.slots:
                if len(self.nodes) >= 128:
                    raise PendingEdit('All 128 device-group slots are reserved, including deleted groups retained for script references')
                self.slots[key] = len(self.nodes)
                self.nodes.append(None)
        source_rows = block(document.tag.root(), 'device groups')
        for key in self.changed:
            row, old = self.values.get(key), groups.values.get(key)
            index = self.slots[key]
            if row:
                node = tree.from_tag(o.layout, source_rows[self.source.index(key)], o.definitions['device groups'])
                if not tags.folder_changed(row, old):
                    # Sapien may have reserved a different slot for the group's current folder.
                    node.raw[40:42] = self.nodes[index].raw[40:42]
            else:
                node = deepcopy(self.nodes[index])
                node.raw[:40] = bytes(40)
                struct.pack_into('<h', node.raw, 40, -1)
            self.nodes[index] = node
            initial, flags = (row['initial'], row['flags']) if row else (0., 0)
            mask = int(old is None or row is None or old['initial'] != initial)
            mask |= int(old is None or row is None or old['flags'] != flags) << 1
            if mask:
                pointer = o.process.sapien_sync_callback + native.SCRATCH + 0xa00
                if o.staging.operations([(11, index, pointer, 0, 0)], deadline)[0] != 1:
                    raise PendingEdit('Sapien has no reserved runtime slot for this device group; reload Live View')
                address, handle = struct.unpack('<QI', o.process.read(pointer, 12))
                self.guards += [(address, struct.pack('<H', handle >> 16)), (address + 12, b'\xff'*4)]
                self.runtime.append((index, initial, flags, mask))
        self.target = [key for key, _ in sorted(self.slots.items(), key=lambda p: p[1])]

    def point(self, point):
        try: return tags.project(point, self.source, self.target)
        except ValueError as exc: raise PendingEdit(str(exc)) from exc

    def committed(self):
        self.groups.slots, self.groups.values = self.slots, self.values
        self.groups.source = self.source
