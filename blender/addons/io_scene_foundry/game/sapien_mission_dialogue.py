"""Publish the mission dialogue reference used by the Reach AI playback code."""
from collections import Counter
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
            scenario = doc.tag.root()
            self.saved_squads = tuple((f's:{index}', doc.value(row, 'name') or '')
                                      for index, row in enumerate(doc.block(scenario, 'squads')))
            self.saved_groups = tuple(doc.value(row, 'name') or '' for row in doc.block(scenario, 'squad groups'))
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

    def apply(self, edit, deadline, *, performance_uses=None):
        self.check()
        if edit == self.accepted:
            return ''
        desired = edit.after
        if desired == self.current:
            self.accepted = edit
            return ''
        with read_only_tags(), ScenarioDocument(self.path, tags_root=self.tags_root, game='reach', must_exist=True) as doc:
            names = tags.validate(doc, edit, current=self.names, uses=performance_uses)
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

    def speakers(self, ai):
        if ai is None:
            squads, groups = self.saved_squads, self.saved_groups
        else:
            squads = tuple((row['key'], row['fields']['name']) for row in ai.model['squads'])
            groups = tuple(row['name'] for row in ai.model['groups'])
        counts = Counter(name.casefold() for name in (*groups, *(name for _, name in squads)))
        result = {}
        for identity, name in squads:
            if not name.strip() or '/' in name or counts[name.casefold()] != 1:
                continue
            try:
                quote(name)
            except ValueError:
                continue
            result[name] = identity
        return result

    def preview(self, client, deadline, line, *, squad='', face_player=False):
        self.check()
        if line not in self.names:
            raise ValueError('Choose a line from the mission dialogue currently loaded in Sapien.')
        def request(expression):
            return client.request(expression, max(.001, deadline-time.monotonic()))

        if not squad or face_player:
            if request('(player_get 0)').raw_value in (0, 0xffffffff):
                raise ValueError('Place the player in Sapien before previewing this line.')
        if squad:
            argument = quote(squad)
            count = request(f'(ai_living_count {argument})').value
            if type(count) is not int or count <= 0:
                raise ValueError(f'Place a living member of {squad} before previewing this line.')
            command = 'ai_play_line_at_player' if face_player else 'ai_play_line'
            expression = f'({command} {argument} {quote(line)})'
        else:
            expression = f'(ai_play_line_on_object (player_get 0) {quote(line)})'
        response = request(expression)
        self.check()
        if not isinstance(response.value, (int, float)) or not isfinite(response.value) or response.value <= 0:
            raise ValueError(f'Sapien could not play {line}. Check its sound variants and game log.')
        return response.value
