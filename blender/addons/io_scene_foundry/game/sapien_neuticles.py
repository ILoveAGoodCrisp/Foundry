"""Publish Reach particle emitters to the scenario the renderer already reads."""
from pathlib import Path, PureWindowsPath
import struct

from . import sapien_sync_native as native
from .sapien_authoring import root_layout
from .sapien_live_scripts import CompiledMemory
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import Dependencies, load_tags
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from ..tags import scenario_neuticles as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_resource_layout import linked_object_resource


STALE = 'Sapien particle emitters changed outside Blender. Reload Live View and Halo Set Dressing.'
LINKED = 'Merge Effect Scenery and Particle Emitters, then reopen Sapien before editing its emitters.'


def packed(row, palette, padding):
    return struct.pack('<h2s6f', tags.index(row, palette), padding, *row.position, *row.rotation)


class Neuticles(CompiledMemory):
    def __init__(self, session, root, source):
        super().__init__(session)
        native.require_ready(self.process)
        self.path = Path(root) / source
        with read_only_tags():
            self.document = ScenarioDocument(self.path, tags_root=root, game='reach', must_exist=True)
        self.current = tags.catalog(self.document)
        self.staging = object.__new__(Staging)
        self.staging.owner = self
        self.dependencies = Dependencies(self.document)
        self.loaded, self.resident = {}, set()
        self.group = self.document.api.parse_group_tag('cpem')
        self.offsets = root_layout()
        self.accepted = self.disk_snapshot = None
        self.held_resource = False
        palette = self.read_block(tags.PALETTE, tags.MAX_PALETTE)
        rows = self.read_block(tags.PLACEMENTS, tags.MAX_PLACEMENTS)
        try:
            self.verify(self.current, palette, rows)
        except PendingEdit:
            try:
                with read_only_tags():
                    resource = linked_object_resource(self.document, 'EFFECTS')
            except (OSError, RuntimeError, ValueError) as exc:
                raise PendingEdit(str(exc)) from exc
            if resource is None:
                raise
            loaded = tags.catalog(self.document, scenario=resource.root())
            self.verify(loaded, palette, rows)
            self.current, self.held_resource = loaded, True

    def read_block(self, name, limit):
        offset, stride = self.offsets[name]
        header = self.root + offset
        pointer, count, guards = self.block_data(header, stride, limit)
        raw = self.process.read(pointer, count * stride) if count else b''
        if raw:
            guards.append((pointer, raw))
        return header, pointer, stride, guards, tuple(raw[i:i+stride] for i in range(0, len(raw), stride))

    def check_disk(self, before):
        stat = self.path.stat()
        stamp = stat.st_size, stat.st_mtime_ns, before.revision
        if stamp != self.disk_snapshot:
            root = self.document.tags_root
            with read_only_tags(), ScenarioDocument(self.path, tags_root=root, game='reach', must_exist=True) as document:
                if tags.catalog(document, before) != before:
                    raise PendingEdit('Particle emitters changed on disk. Reload Halo Set Dressing.')
            self.disk_snapshot = stamp

    def apply(self, edit, deadline):
        self.check()
        if edit == self.accepted:
            return ''
        self.check_disk(edit.before)
        try:
            tags.validate(edit, edit.before, self.document.tags_root)
        except ValueError as exc:
            raise PendingEdit(str(exc)) from exc
        if self.held_resource:
            if tags.values(edit.before) != tags.values(edit.after):
                raise PendingEdit(LINKED)
            self.accepted = edit
            return ''
        if self.accepted is None and self.current.revision == edit.before.revision:
            self.current = tags.catalog(self.document, edit.before)
        before, desired = self.current, edit.after
        if tags.values(before) == tags.values(desired):
            self.current, self.accepted = desired, edit
            return ''

        palette = self.read_block(tags.PALETTE, tags.MAX_PALETTE)
        rows = self.read_block(tags.PLACEMENTS, tags.MAX_PLACEMENTS)
        self.verify(before, palette, rows)

        old_rows = {r.uid: raw for r, raw in zip(before.rows, rows[4])}
        target_indices = tags.indices(desired)
        target_rows = [packed(row, target_indices, old_rows.get(row.uid, bytes(4))[2:4]) for row in desired.rows]
        palette_changed = before.palette != desired.palette
        old_paths = {p.uid: p.path for p in before.palette}
        new_paths = {p.uid: p.path for p in desired.palette}
        requests = [tags.tag_path(p.path) for p in desired.palette if p.path and old_paths.get(p.uid) != p.path]
        previous = {r.uid: r for r in before.rows}
        for row in desired.rows:
            if row != previous.get(row.uid) and new_paths.get(row.palette):
                requests.append(tags.tag_path(new_paths[row.palette]))
        load_tags(self, self.dependencies, requests, deadline, self.loaded, self.resident)

        resize_rows = len(target_rows) != len(rows[4])
        candidates = ((palette_changed, palette, len(desired.palette), tags.MAX_PALETTE),
                      (resize_rows, rows, len(target_rows), tags.MAX_PLACEMENTS))
        jobs = [(header, guards[0][1], count, stride, limit)
                for replace, (header, _, stride, guards, _), count, limit in candidates if replace]
        arena = Arena(self, capacity=len(jobs)) if jobs else None
        scratch = self.process.sapien_sync_callback + native.SCRATCH + 0x800
        writes = []
        try:
            replacements = {}
            if arena:
                allocations = ((count, stride, previous[8:], limit) for _, previous, count, stride, limit in jobs)
                staged = arena.allocate_many(allocations, deadline)
                for replacement, (header, previous, _, _, _) in zip(staged, jobs):
                    writes.append((header, previous, replacement.header))
                    replacements[header] = replacement, previous
            if palette_changed:
                pointer = replacements[palette[0]][0].address
                for index, entry in enumerate(desired.palette):
                    if entry.path:
                        path = tags.tag_path(entry.path)
                        # Intern every reference in the detached table. The
                        # active entries retain their names and datums even
                        # if allocation or resource loading is rejected.
                        name = str(PureWindowsPath(entry.path).with_suffix('')).encode('ascii') + b'\0'
                        self.process.write(scratch, name)
                        self.staging.operations([(9, pointer + index * palette[2], self.group, scratch,
                                                  self.loaded.get(path, 0xffffffff))], deadline)
            else:
                for index, (entry, raw) in enumerate(zip(before.palette, palette[4])):
                    if entry.path and (datum := self.loaded.get(tags.tag_path(entry.path))) is not None:
                        value = struct.pack('<I', datum)
                        if raw[12:] != value:
                            writes.append((palette[1] + index*palette[2] + 12, raw[12:], value))
            if resize_rows:
                if target_rows:
                    arena.write(replacements[rows[0]][0].address, b''.join(target_rows))
            else:
                writes.extend((rows[1] + i*rows[2], old, new)
                              for i, (old, new) in enumerate(zip(rows[4], target_rows)) if old != new)

            # The native spawn pass reads both live blocks each frame on the
            # update thread. Existing particles retain their native lifetime.
            guards = palette[3] + rows[3] + (arena.guards if arena else [])
            native.exchange(self.session, self.expected, guards, writes, deadline)
            for replacement, previous in replacements.values():
                arena.published(replacement, previous)
        finally:
            if arena:
                arena.close(deadline)
        self.current, self.accepted = desired, edit
        return 'Particle emitters updated in Sapien.'

    def verify(self, model, palette, rows):
        if (len(palette[4]), len(rows[4])) != (len(model.palette), len(model.rows)):
            raise PendingEdit(STALE)
        loaded = {}
        for entry, raw in zip(model.palette, palette[4]):
            group, token, length, datum = struct.unpack('<4I', raw)
            if length > 255:
                raise PendingEdit(STALE)
            name = self.process.read(self.pointer(token, length + 1), length + 1)[:-1].decode('ascii') if length else ''
            if bool(entry.path) != bool(name):
                raise PendingEdit(STALE)
            if entry.path:
                path = tags.tag_path(entry.path)
                if group != self.group or PureWindowsPath(name).as_posix().lower() + '.' + tags.EXTENSION != path:
                    raise PendingEdit(STALE)
                if datum != 0xffffffff:
                    loaded[path] = datum
        indices = tags.indices(model)
        for row, raw in zip(model.rows, rows[4]):
            if raw != packed(row, indices, raw[2:4]):
                raise PendingEdit(STALE)
        self.loaded.update(loaded)
