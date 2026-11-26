"""Publish the mission dialogue reference used by the Reach AI playback code."""
from math import isfinite
from pathlib import PureWindowsPath
import struct
import time

from . import sapien_sync_native as native
from .object_transform import key
from .reach_model import quote
from .sapien_authoring import root_layout
from .sapien_edit_status import PendingEdit
from .sapien_live_scripts import CompiledMemory
from .sapien_palettes import Dependencies, load_tags, tag_path
from .sapien_staging import Arena
from ..tags import scenario_mission_dialogue as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


class MissionDialogue(CompiledMemory):
    def __init__(self, session, root, source):
        super().__init__(session)
        native.require_ready(self.process)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise PendingEdit('The mission dialogue belongs to another scenario.')
        if root_layout()[tags.BLOCK] != (0x670, 16):
            raise PendingEdit('Unverified Reach mission dialogue layout.')
        self.header = self.root + 0x670
        self.path, self.tags_root = root/source, root
        with read_only_tags(), ScenarioDocument(self.path, tags_root=root, game='reach', must_exist=True) as doc:
            self.document = doc
            self.dependencies = Dependencies(doc)
            self.current = tags.catalog(doc)
        self.staging = self
        self.loaded, self.resident = {}, set()
        self.names = tags.lines(root, self.current.path)
        self.accepted = None
        actual, datum, self.guards = self.capture(self.header)
        if actual != self.current:
            raise PendingEdit('The loaded mission dialogue differs from the scenario tag. Reopen Live View.')
        if actual.path and datum != 0xffffffff:
            path = tag_path(actual.path)
            self.loaded[path] = datum
            self.resident.add(path)

    def capture(self, header):
        at, count, guards = self.block_data(header, 16, 1)
        if not count:
            return tags.Reference(False), 0xffffffff, guards
        raw = self.process.read(at, 16)
        guards.append((at, raw))
        group, token, length, datum = struct.unpack('<4I', raw)
        if length > 255 or length and group != tags.GROUP:
            raise PendingEdit('Unexpected mission dialogue tag reference in Sapien.')
        if not length:
            return tags.Reference(True), datum, guards
        address = self.pointer(token, length+1)
        name = self.process.read(address, length+1)
        if not name.endswith(b'\0') or b'\0' in name[:-1]:
            raise PendingEdit('Unexpected mission dialogue name in Sapien.')
        guards.append((address, name))
        return tags.Reference(True, tags.relative(name[:-1].decode('ascii')+tags.EXTENSION)), datum, guards

    def operations(self, operations, deadline):
        return native.exchange(self.session, self.expected, self.guards, (), deadline, operations=operations)

    def script_guards(self, names):
        if set(self.names).issubset(names):
            return []
        self.load_strings()
        offset, _, _ = self.fields['hs syntax datums']
        at, count, guards = self.block_data(self.root+offset, 24, 65536)
        data = self.process.read(at, count*24) if count else b''
        previous = set(self.names)
        needed = set()
        for i, (salt, _, kind, flags, _, _, identifier, _) in enumerate(struct.iter_unpack('<4H4I', data)):
            if not salt or kind != tags.AI_LINE or flags & 9 != 9 or flags & 20 or identifier in (0, 0xffffffff):
                continue
            name = self.strings.get(identifier)
            if name is None:
                needed.update(previous)
            elif name in previous:
                needed.add(name)
            guards.append((at+i*24, data[i*24:(i+1)*24]))
        tags.line_names_preserved(needed, names)
        return guards

    def apply(self, edit, deadline):
        self.check()
        if edit == self.accepted:
            return ''
        desired = edit.after
        if desired == self.current:
            self.accepted = edit
            return ''
        with read_only_tags(), ScenarioDocument(self.path, tags_root=self.tags_root, game='reach', must_exist=True) as doc:
            names = tags.validate(doc, edit)
        scripts = self.script_guards(names)
        datum = 0xffffffff
        if desired.path:
            path = tag_path(desired.path)
            load_tags(self, self.dependencies, (path,), deadline, self.loaded, self.resident)
            datum = self.loaded[path]
        old = self.guards[0][1]
        arena = Arena(self, capacity=1)
        try:
            candidate = arena.allocate(int(desired.present), 16, old[8:], deadline, limit=1)
            if desired.path:
                scratch = self.process.sapien_sync_callback+native.SCRATCH+0x800
                stem = str(PureWindowsPath(desired.path).with_suffix(''))
                self.process.write(scratch, stem.encode('ascii')+b'\0')
                self.operations([(9, candidate.address, tags.GROUP, scratch, datum)], deadline)
            actual, staged_datum, staged_guards = self.capture(candidate.slot)
            if actual != desired or staged_datum != datum:
                raise PendingEdit('Sapien could not prepare the mission dialogue reference.')
            native.exchange(self.session, self.expected, self.guards+scripts+staged_guards,
                            [(self.header, old, candidate.header)], deadline)
            arena.published(candidate, old)
            self.guards = [(self.header, candidate.header), *staged_guards[1:]]
            self.current, self.names, self.accepted = desired, names, edit
        finally:
            arena.close(deadline)
        return 'Mission dialogue is updated in Sapien.'

    def preview(self, client, deadline, line):
        self.check()
        if line not in self.names:
            raise ValueError('Choose a line from the mission dialogue currently loaded in Sapien.')
        player = client.request('(player_get 0)', max(.001, deadline-time.monotonic())).raw_value
        if player in (0, 0xffffffff):
            raise ValueError('Place the player in Sapien before previewing a line.')
        response = client.request(f'(ai_play_line_on_object (player_get 0) {quote(line)})', max(.001, deadline-time.monotonic()))
        self.check()
        if not isinstance(response.value, (int, float)) or not isfinite(response.value) or response.value <= 0:
            raise ValueError(f'Sapien could not play {line}. Check its sound variants and game log.')
        return response.value
