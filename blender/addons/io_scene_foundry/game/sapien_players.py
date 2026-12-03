"""Guarded Reach player-start/profile edits on Sapien's serialized worker."""
from copy import copy
from pathlib import Path, PureWindowsPath
import struct

from .sapien_authoring import Memory, root_layout, editor_folder_guards
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_script_point_sets import Staging
from .sapien_palettes import Dependencies
from .sapien_mission import references
from .sapien_staging import Arena
from . import sapien_sync_native as native
from ..tags import scenario_players as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_ai import block
from ..tags.scenario_markers import block_definition, block_fields


def player_references(owner, mapping, deadline):
    """Preserve each live player's chosen respawn profile during compaction."""
    if not any(i != j for i, j in mapping.items()):return [], []
    p = owner.process
    slot = p.sapien_sync_callback + native.SCRATCH + 0x600
    owner.staging.operations([(17, slot, 0, 0, 0)], deadline)
    address, pool = struct.unpack('<QQ', p.read(slot, 16))
    guards = [(address, struct.pack('<Q', pool))]
    if not pool:return guards, []
    header = p.read(pool, 0x58)
    stride = struct.unpack_from('<Q', header, 0x20)[0]
    count = struct.unpack_from('<I', header, 0x44)[0]
    data = struct.unpack_from('<Q', header, 0x50)[0]
    if header[:32].split(b'\0', 1)[0] != b'players' or not header[0x31] or not 0x1b4 <= stride <= 0x10000 or count > 16:
        raise PendingEdit('Unexpected Reach player table; profile deletion is paused.')
    if count and data < 0x10000:raise PendingEdit('The player table is not ready.')
    guards.extend(((pool + 0x20, header[0x20:0x28]), (pool + 0x44, header[0x44:0x48]), (pool + 0x50, header[0x50:0x58])))
    writes = []
    for i in range(count):
        at = data + i * stride
        salt = p.read(at, 2);guards.append((at, salt))
        if not struct.unpack('<H', salt)[0]:continue
        raw = p.read(at + 0x1b0, 4);index = struct.unpack('<i', raw)[0]
        target = mapping.get(index, index)
        if target is None:raise PendingEdit('A live player uses this starting profile. Select another respawn profile before deleting it.')
        guards.append((at + 0x1b0, raw))
        if target != index:writes.append((at + 0x1b0, raw, struct.pack('<i', target)))
    return guards, writes


class Players(Memory):
    def __init__(self, session, root, source, deadline):
        super().__init__(session)
        native.require_ready(self.process)
        self.root_path, self.source = Path(root), source
        with read_only_tags():self.document = ScenarioDocument(self.root_path/source, tags_root=root, game='reach', must_exist=True)
        self.layout = Layout()
        self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        self.dependencies = Dependencies(self.document)
        self.loaded = {}
        self.current = tags.catalog(self.document)
        self.baselines = {self.current.revision: self.current}
        self.documents = {self.current.revision: self.document.tag.write_to_bytes()}
        self.accepted = None
        self.capture(self.current, self.document)

    def fields(self, name):
        definition = block_definition('reach', name)['struct']
        return [(n, at, size, spec) for n, at, size, spec in self.layout.fields(definition)
                if n in block_fields('reach', name) and spec['type'] != 'tag_reference']

    def capture(self, catalog, doc):
        self.raw, self.addresses, self.guards = {}, {}, []
        for name, entries in ((tags.STARTS, catalog.starts), (tags.PROFILES, catalog.profiles)):
            offset, stride = root_layout()[name]
            addresses, guards = self.block(self.root + offset, stride, 256)
            self.guards.extend(guards)
            if len(addresses) != len(entries):raise PendingEdit('Loaded player starts/profiles differ from the saved tag. Reload Live View.')
            for entry, row, address in zip(entries, block(doc.tag.root(), name), addresses):
                raw = self.process.read(address, stride)
                if any(raw[at:at+size] != row.raw[at:at+size] for _, at, size, _ in self.fields(name)):
                    raise PendingEdit('A player start or profile differs from Blender. Reload Live View to restore Blender authority.')
                if name == tags.PROFILES:
                    for key, (_, extension, at) in tags.REFERENCES.items():
                        path = getattr(entry, key)
                        datum = struct.unpack_from('<I', raw, at+12)[0]
                        if path and datum != 0xffffffff:
                            actual = str(PureWindowsPath(self.process.dropped_tag_name(datum))).lower()
                            if actual != str(PureWindowsPath(path).with_suffix('')):
                                raise PendingEdit('A starting-profile dependency changed in Sapien. Reload Live View.')
                        if path:self.loaded.setdefault(path, datum)
                self.raw[entry.uid], self.addresses[entry.uid] = raw, address

    def baseline(self, edit):
        revision = edit.before.revision
        if revision not in self.baselines:
            with read_only_tags(), ScenarioDocument(self.root_path/self.source, tags_root=self.root_path, game='reach', must_exist=True) as doc:
                cat = tags.catalog(doc, edit.before);data = doc.tag.write_to_bytes()
            if cat.revision != revision or tags.values(cat) != tags.values(self.current):
                raise PendingEdit('Player definitions changed outside Blender. Reload Live View and the workspace.')
            self.baselines[revision], self.documents[revision] = cat, data
        base = self.baselines[revision]
        tags.validate(edit, base)
        if self.accepted is None:
            if tags.values(self.current) != tags.values(edit.before):raise PendingEdit('The loaded player definitions have a different baseline.')
            pairs = tuple(zip((*self.current.starts, *self.current.profiles), (*edit.before.starts, *edit.before.profiles)))
            self.raw = {b.uid: self.raw[a.uid] for a, b in pairs}
            self.addresses = {b.uid: self.addresses[a.uid] for a, b in pairs}
            self.current = edit.before
        return base

    def tag_operation(self, opcode, path, deadline):
        extension = PureWindowsPath(path).suffix[1:]
        group = self.document.api.parse_group_tag(next(g for g, e in self.dependencies.groups.items() if e == extension))
        pointer = self.process.sapien_sync_callback + native.SCRATCH + 0x800
        self.process.write(pointer, str(PureWindowsPath(path).with_suffix('')).encode('ascii') + b'\0')
        return self.staging.operations([(opcode, group, pointer, 0, 0)], deadline)[0]

    def prepare(self, desired, deadline):
        wanted = tuple(dict.fromkeys(getattr(r, key) for r in desired.profiles for key in tags.REFERENCES if getattr(r, key)))
        missing = [path for path in wanted if path not in self.loaded]
        def resident(path):return self.tag_operation(10, path, deadline) != 0xffffffff
        self.dependencies.validate(missing, deadline, resident)
        for path in missing:
            datum = self.tag_operation(8, path, deadline)
            self.check()
            if datum == 0xffffffff:raise PendingEdit(f'Sapien could not load {path}; the previous profile is unchanged.')
            self.loaded[path] = datum

    def folder_guards(self, desired, doc):
        return editor_folder_guards(self, doc, desired.folders, tags.assigned_folders(self.current, desired))

    def replace_tables(self, desired, doc, guards, deadline):
        mapping = tags.profile_map(self.current, desired)
        script_guards, writes = references(self, (), (), mapping={'PROFILE': mapping},
                                           types={'PROFILE': tags.TYPE}, labels={'PROFILE': 'starting_profile'})
        player_guards, player_writes = player_references(self, mapping, deadline)
        guards = list(dict([*guards, *script_guards, *player_guards]).items())
        writes.extend(player_writes)
        self.prepare(desired, deadline)

        layout = root_layout()
        jobs = []
        requests = []
        for name, entries in ((tags.STARTS, desired.starts), (tags.PROFILES, desired.profiles)):
            offset, stride = layout[name]
            header = self.root + offset
            previous = self.process.read(header, 12)
            jobs.append((name, entries, stride, header, previous))
            requests.append((len(entries), stride, previous[8:], 256))

        scratch = self.process.sapien_sync_callback + native.SCRATCH + 0x800
        arena = Arena(self, capacity=len(jobs))
        try:
            replacements = arena.allocate_many(requests, deadline)
            for replacement, (name, entries, stride, header, previous) in zip(replacements, jobs):
                fields = self.fields(name)
                for index, (entry, row) in enumerate(zip(entries, block(doc.tag.root(), name))):
                    address = replacement.address + index * stride
                    raw = bytearray(self.raw.get(entry.uid, row.raw))
                    for _, at, size, _ in fields:
                        raw[at:at + size] = row.raw[at:at + size]
                    if name == tags.PROFILES:
                        allocated = self.process.read(address, len(raw))
                        for _, _, at in tags.REFERENCES.values():
                            raw[at:at + 16] = allocated[at:at + 16]
                    arena.write(address, bytes(raw))
                    if name == tags.PROFILES:
                        for field, (_, extension, at) in tags.REFERENCES.items():
                            if path := getattr(entry, field):
                                group = self.document.api.parse_group_tag('weap' if extension == 'weapon' else 'eqip')
                                name_bytes = str(PureWindowsPath(path).with_suffix('')).encode('ascii') + b'\0'
                                self.process.write(scratch, name_bytes)
                                self.staging.operations([(9, address + at, group, scratch, self.loaded[path])], deadline)
                writes.append((header, previous, replacement.header))

            native.exchange(self.session, self.expected, guards + arena.guards, writes, deadline)
            for replacement, (_, _, _, _, previous) in zip(replacements, jobs):
                arena.published(replacement, previous)
        finally:
            arena.close(deadline)

    def apply(self, edit, deadline):
        self.check()
        if self.accepted == edit:return ''
        try:
            base = self.baseline(edit)
            doc = copy(self.document)
            doc._tag = doc.api.TagFile.read_from_bytes(self.documents[base.revision])
            if (edit.after.folders is not None and edit.after.folders != base.folders
                    and (tags.assigned_folders(edit.before, edit.after) or tags.assigned_folders(self.current, edit.after))):
                # The object editor may have added and saved folders since this
                # player baseline. Only refresh the folder table in our scratch tag.
                with read_only_tags(), ScenarioDocument(self.root_path/self.source, tags_root=self.root_path,
                                                        game='reach', must_exist=True) as saved:
                    block(doc.tag.root(), 'editor folders').copy_from(block(saved.tag.root(), 'editor folders'))
            desired = tags.stage(doc, edit).catalog
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        if (desired.starts, desired.profiles) == (self.current.starts, self.current.profiles):
            self.accepted = edit;return ''
        guards = [*self.guards, *self.folder_guards(desired, doc)]
        for uid, raw in self.raw.items():
            address = self.addresses[uid]
            if self.process.read(address, len(raw)) != raw:
                raise native.ReloadRequired('Player definitions changed in Sapien. Reload Live View to apply the Blender draft.')
            guards.extend((address+i, raw[i:i+64]) for i in range(0, len(raw), 64))
        structural = ([r.uid for r in desired.starts] != [r.uid for r in self.current.starts]
                      or [r.uid for r in desired.profiles] != [r.uid for r in self.current.profiles]
                      or any(tuple(getattr(a, k) for k in tags.REFERENCES) != tuple(getattr(b, k) for k in tags.REFERENCES)
                             for a, b in zip(self.current.profiles, desired.profiles)))
        if not structural:
            writes = []
            for name, entries in ((tags.STARTS, desired.starts), (tags.PROFILES, desired.profiles)):
                for entry, row in zip(entries, block(doc.tag.root(), name)):
                    old = self.raw[entry.uid];raw = bytearray(old)
                    for _, at, size, _ in self.fields(name):raw[at:at+size] = row.raw[at:at+size]
                    for i in range(0, len(raw), 64):
                        if raw[i:i+64] != old[i:i+64]:writes.append((self.addresses[entry.uid]+i, old[i:i+64], bytes(raw[i:i+64])))
            if writes:native.exchange(self.session, self.expected, list(dict(guards).items()), writes, deadline)
        else:
            self.replace_tables(desired, doc, guards, deadline)
        try:
            self.check()
            self.capture(desired, doc)
        except Exception:
            # A successful publication may no longer match our last acknowledged draft.
            self.process.sapien_sync_uncertain = True
            raise
        self.current, self.accepted = desired, edit
        return 'Player starts and profiles updated in Sapien.'
