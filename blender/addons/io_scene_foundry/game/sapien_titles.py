"""Update Reach title definitions and chapter text through the editor bridge."""
from contextlib import ExitStack
from pathlib import PureWindowsPath
import struct

from . import sapien_sync_native as native
from .object_transform import key
from .sapien_authoring import Memory, TABLE, root_layout
from .sapien_chapter_text import CHAPTER_TAG, Chapters
from .sapien_mission import references
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import Dependencies, load_tags, tag_path
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from ..tags import scenario_titles as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


STRIDE = 48


class Titles(Memory):
    def __init__(self, session, root, source, deadline):
        super().__init__(session)
        native.require_ready(self.process)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise PendingEdit('The titles belong to a different scenario.')
        if root_layout()[tags.BLOCK] != (0x484, STRIDE):
            raise ValueError('Unverified Reach title layout.')
        self.header = self.root + 0x484
        self.text_address = self.header + 12 + 16  # after the title block and custom object names reference
        self.path, self.root_path = root / source, root
        with read_only_tags(), ScenarioDocument(self.path, tags_root=root, game='reach', must_exist=True) as doc:
            self.current = tags.catalog(doc)
            self.dependencies = Dependencies(doc)
            self.document = doc
        self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        self.loaded, self.resident = {}, set()
        self.chapters = Chapters(self)
        self.accepted = None
        self.baselines = set()
        _, self.raw, _ = self.read_rows()
        self.raw_text = self.process.read(self.text_address, 16)
        self.staging.intern((r.name for r in self.current.titles), deadline)
        if len(self.raw) != len(self.current.titles) or any(
                tags.pack(row, self.staging.strings[row.name], raw) != raw
                for row, raw in zip(self.current.titles, self.raw)):
            raise PendingEdit('Loaded title definitions differ from the saved scenario. Reload Sapien.')
        if self.current.text:
            path = tag_path(self.current.text)
            datum = struct.unpack_from('<I', self.raw_text, 12)[0]
            if struct.unpack_from('<I', self.raw_text)[0] != CHAPTER_TAG:
                raise PendingEdit('Loaded chapter text has an unexpected tag type.')
            if datum != 0xffffffff:
                pointer = self.process.sapien_sync_callback + native.SCRATCH + 0x800
                self.process.write(pointer, str(PureWindowsPath(path).with_suffix('')).encode('ascii') + b'\0')
                if self.staging.operations([(10, CHAPTER_TAG, pointer, 0, 0)], deadline)[0] != datum:
                    raise PendingEdit('Loaded chapter text differs from the saved scenario.')
                self.loaded[path] = datum
                self.resident.add(path)
        self.slots = {}

    def read_rows(self):
        at, count, guards = self.block_data(self.header, STRIDE, tags.LIMIT)
        raw = self.process.read(at, count * STRIDE) if count else b''
        if raw:
            guards.append((at, raw))
        return at, tuple(raw[i:i + STRIDE] for i in range(0, len(raw), STRIDE)), guards

    def chapter(self, path, deadline):
        datum, stem = 0xffffffff, ''
        if path:
            path = tag_path(path)
            load_tags(self, self.dependencies, (path,), deadline, self.loaded, self.resident)
            datum, stem = self.loaded[path], str(PureWindowsPath(path).with_suffix(''))
        scratch = self.process.sapien_sync_callback + native.SCRATCH
        staged, name = scratch + 0x600, scratch + 0x800
        # The engine setter requires an initialized name token even in a
        # detached reference. It replaces the token in the private record.
        # Borrow a valid token, with the datum cleared to avoid changing a
        # loaded reference or invoking replacement logic for its old asset.
        token = self.name_token(self.raw_text)
        if token is None:
            offset, stride = root_layout()['structure bsps']
            address, count, _ = self.block_data(self.root + offset, stride, 32)
            if count:
                token = self.name_token(self.process.read(address, 16))
        if token is None:
            raise PendingEdit('Sapien has no initialized tag name for replacing chapter text. Reopen Live View after saving.')
        self.process.write(staged, struct.pack('<4I', CHAPTER_TAG, token, 0, 0xffffffff))
        self.process.write(name, stem.encode('ascii') + b'\0')
        self.staging.operations([(9, staged, CHAPTER_TAG, name, datum)], deadline)
        return self.process.read(staged, 16)

    def name_token(self, raw):
        token, length = struct.unpack_from('<II', raw, 4)
        if not token or length > 255:
            return None
        table = self.process.base + TABLE + (token >> 28) * 8
        page, = struct.unpack('<Q', self.process.read(table, 8))
        address = (page + token*4) & 0xffffffffffffffff
        if 0x10000 <= address < 0x00007fffffffffff - length:
            data = self.process.read(address, length + 1)
            if data[-1:] == b'\0' and b'\0' not in data[:-1]:
                return token
        return None

    def check_baseline(self, before):
        if self.accepted is None:
            if tags.values(self.current) != tags.values(before):
                raise PendingEdit('Blender and Sapien have different cutscene title baselines.')
            self.slots = {row.uid: i for i, row in enumerate(before.titles)}
            self.current = before
        elif before not in self.baselines:
            if tags.values(tags.read(self.path, self.root_path)) != tags.values(before):
                raise PendingEdit('Cutscene titles changed outside Blender. Reload the title draft.')
        self.baselines.add(before)

    def apply(self, edit, deadline):
        self.check()
        before, after = edit.before, edit.after
        tags.validate(before, after)
        self.check_baseline(before)
        if edit == self.accepted:
            return ''
        at, old, guards = self.read_rows()
        if old != self.raw or self.process.read(self.text_address, 16) != self.raw_text:
            raise PendingEdit('The loaded titles changed outside Blender. Reload Sapien before editing them.')
        wanted = {row.uid: row for row in after.titles}
        removed = {self.slots[row.uid]: None for row in self.current.titles if row.uid not in wanted}
        guards.extend(references(self, (), (), mapping={'TITLE': removed}, types={'TITLE': tags.HS_TYPE},
                                labels={'TITLE': 'a removed cutscene title'})[0])
        slots, rows = dict(self.slots), list(old)
        for row in after.titles:
            if row.uid not in slots:
                slots[row.uid] = len(rows)
                rows.append(bytes(STRIDE))
        if len(rows) > tags.LIMIT:
            raise PendingEdit('The live title slots are full. Stop Live View before saving, then reopen Sapien.')
        # Keep title indices held by the engine or running scripts. The tag
        # writer compacts the layout and remaps saved operands independently.
        for i in removed:
            rows[i] = bytes(4) + rows[i][4:]
        self.staging.intern((r.name for r in after.titles), deadline)
        for row in after.titles:
            i = slots[row.uid]
            rows[i] = tags.pack(row, self.staging.strings[row.name], rows[i])
        chapter = self.chapter(after.text, deadline) if after.text != self.current.text else self.raw_text
        guards.append((self.text_address, self.raw_text))
        writes = [(self.text_address, self.raw_text, chapter)] if chapter != self.raw_text else []
        with ExitStack() as stack:
            if edit.chapter is not None and (self.accepted is None or self.accepted.chapter != edit.chapter
                                             or self.raw_text != chapter):
                stack.enter_context(self.chapters.prepare(after.text, chapter, edit.chapter, guards, writes, deadline))
            staged = None
            if len(rows) == len(old):
                writes.extend((at + i*STRIDE, prior, updated) for i, (prior, updated) in enumerate(zip(old, rows))
                              if prior != updated)
            else:
                previous = guards[0][1]
                arena = Arena(self)
                stack.callback(arena.close, deadline)
                staged = arena.allocate(len(rows), STRIDE, previous[8:], deadline, limit=tags.LIMIT)
                arena.write(staged.address, b''.join(rows))
                writes.append((self.header, previous, staged.header))
            if writes:
                native.exchange(self.session, self.expected, guards, writes, deadline)
            if staged is not None:
                arena.published(staged, previous)
        self.raw, self.raw_text, self.slots = tuple(rows), chapter, slots
        self.current, self.accepted = after, edit
        return 'Cutscene titles updated in Sapien.'
