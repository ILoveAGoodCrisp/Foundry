"""Publish a private Unicode tag's rows and UTF-8 pool in one engine update."""
from contextlib import contextmanager
import struct

from . import sapien_sync_native as native
from .sapien_authoring import TABLE
from .sapien_clusters import tag_address
from .sapien_objective_tree import PendingEdit
from .sapien_staging import Arena
from ..tags import scenario_chapter_text as tags


CHAPTER_TAG = 0x756e6963  # unic
POOL_OFFSET = 24
DATA_HEADER = 20


def pointer(owner, raw, size, guards, *, label='chapter text'):
    token, = struct.unpack_from('<I', raw, 12)
    address = owner.process.base + TABLE + (token >> 28) * 8
    page = owner.process.read(address, 8)
    target = (int.from_bytes(page, 'little') + token*4) & 0xffffffffffffffff
    if not 0x10000 <= target < 0x7fffffffffff - size:
        raise PendingEdit(f'The loaded {label} has an invalid data address.')
    guards.append((address, page))
    return target


class DataSwap:
    """Own a detached tag_data until it is published, then retire the old one."""
    def __init__(self, owner, address, previous, payload, guards, deadline):
        self.owner, self.previous, self.deadline = owner, previous, deadline
        p = owner.process
        self.slot = p.sapien_sync_callback + native.SCRATCH + 0x400
        p.write(self.slot, bytes(4) + previous[4:12] + bytes(4) + previous[16:])
        try:
            if owner.staging.operations([(41, 1, self.slot, len(payload), 0)], deadline) != [1]:
                raise PendingEdit('Sapien could not allocate chapter text.')
            staged = p.read(self.slot, DATA_HEADER)
            if int.from_bytes(staged[:4], 'little') != len(payload):
                raise PendingEdit('The native chapter allocation has the wrong size.')
            if payload:
                p.write(pointer(owner, staged, len(payload), guards), payload)
            self.write = address, previous, staged
        except BaseException:
            self.close()
            raise

    def published(self):
        try:
            self.owner.process.write(self.slot, self.previous)
        except BaseException:
            self.owner.process.sapien_sync_uncertain = True
            raise

    def close(self):
        if not getattr(self.owner.process, 'sapien_sync_uncertain', False):
            self.owner.staging.operations([(41, 1, self.slot, 0, 0)], self.deadline)


class Chapters:
    def __init__(self, owner):
        self.owner = owner
        self.published = {}

    def packed(self, contents, deadline):
        staging = self.owner.staging
        staging.intern((name for name, _ in contents.rows), deadline)
        return b''.join(tags.ROW.pack(staging.strings[name], *offsets) for name, offsets in contents.rows)

    @contextmanager
    def prepare(self, path, reference, edit, guards, writes, deadline):
        """Stage both portions of the tag, then acknowledge the caller's commit."""
        owner = self.owner
        if tags.private_path(owner.path, owner.root_path, path) is None:
            raise PendingEdit('Make an editable copy of the chapter text before previewing translations.')
        desired = tags.project(edit)
        datum, = struct.unpack_from('<I', reference, 12)
        root, ancestry = tag_address(owner, datum, path, tag_group=CHAPTER_TAG,
                                     suffix=tags.EXTENSION, label='chapter text')
        p = owner.process
        row_address, count, row_guards = owner.block_data(root, tags.ROW.size, tags.MAX_ROWS)
        previous_rows = p.read(row_address, count*tags.ROW.size) if count else b''
        pool_header = root + POOL_OFFSET
        header = p.read(pool_header, DATA_HEADER)
        size, = struct.unpack_from('<I', header)
        if size > tags.MAX_BYTES:
            raise PendingEdit('The loaded chapter text exceeds the tag’s supported size.')
        guards.extend(ancestry + row_guards + [(pool_header, header)])
        data_address = pointer(owner, header, size, guards) if size else 0
        previous_pool = p.read(data_address, size) if size else b''
        baseline = self.published.get(datum)
        if baseline is None:
            try:
                loaded = tags.read(owner.root_path, path).contents
            except (OSError, RuntimeError, ValueError) as exc:
                raise PendingEdit(f'Cannot read chapter text: {exc}') from exc
            baseline = self.packed(loaded, deadline), loaded.pool
        if (previous_rows, previous_pool) != baseline:
            raise PendingEdit('Sapien’s chapter text differs from its source. Reload Live View before editing it.')
        self.published.setdefault(datum, baseline)

        target_rows = self.packed(desired, deadline)
        if previous_rows == target_rows and previous_pool == desired.pool:
            yield
            return
        if previous_rows:
            guards.append((row_address, previous_rows))
        if previous_pool:
            guards.append((data_address, previous_pool))
        arena = replacement = data = None
        try:
            if len(target_rows) != len(previous_rows):
                old_header = row_guards[0][1]
                arena = Arena(owner)
                replacement = arena.allocate(len(desired.rows), tags.ROW.size, old_header[8:], deadline, limit=tags.MAX_ROWS)
                if target_rows:
                    arena.write(replacement.address, target_rows)
                writes.append((root, old_header, replacement.header))
            else:
                for offset in range(0, len(target_rows), tags.ROW.size):
                    old = previous_rows[offset:offset + tags.ROW.size]
                    new = target_rows[offset:offset + tags.ROW.size]
                    if old != new:
                        writes.append((row_address + offset, old, new))
            if previous_pool != desired.pool:
                data = DataSwap(owner, pool_header, header, desired.pool, guards, deadline)
                writes.append(data.write)
            yield
            try:
                if replacement is not None:
                    arena.published(replacement, old_header)
                if data is not None:
                    data.published()
            except BaseException:
                owner.process.sapien_sync_uncertain = True
                raise
            self.published[datum] = target_rows, desired.pool
        finally:
            try:
                if data is not None:
                    data.close()
            finally:
                if arena is not None:
                    arena.close(deadline)
