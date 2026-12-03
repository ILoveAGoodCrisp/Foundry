"""Publish Reach wetness atlases through the native renderer tag loader."""
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path, PureWindowsPath
import struct
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from . import sapien_sync_native as native
from .sapien_authoring import Memory
from .sapien_clusters import tag_address
from .sapien_objective_tree import PendingEdit
from ..tags import scenario_wetness as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_save_history import transaction


LIGHTMAP = 0x734c6454
LIGHTMAP_BSP = int.from_bytes(b'Lbsp', 'big')
WETNESS = 0x7765746e
BITMAP = 0x6269746d
FORMATS = {'dxt5': 0x10, 'a8r8g8b8': 0x0b}
BITMAPS = 0x7c
BITMAP_REFERENCE = 0x1c
AIRPROBE_OFFSET = 0x10
PROBE_WORDS = 0x2c
PROBE_ROWS = 0x38
INSTANCE_OFFSETS = 0x50
LIGHTMAP_AIRPROBES = 0x12c  # Reach Sapien's loaded lightmap BSP layout.
AIRPROBE_STRIDE = 56
LIGHTING_REFRESH = 'render_debug_object_lighting_refresh'


def lightmap_binding(memory, path):
    header = memory.root + 0x708
    reference = memory.process.read(header, 16)
    datum = struct.unpack_from('<I', reference, 12)[0]
    root, guards = tag_address(memory, datum, path, tag_group=LIGHTMAP,
                               suffix='.scenario_lightmap', label='scenario lightmap')
    guards.append((header, reference))
    return root, guards


@dataclass
class Binding:
    original: bytes
    stamp: bytes
    layout: str
    active: bytes
    desired: bytes
    probes: bytes
    slot: int = -1
    airprobes: str = ''
    words: tuple[int, ...] = ()
    airprobe_offset: int | None = None


class Wetness(Memory):
    def __init__(self, session, root, source):
        super().__init__(session)
        native.require_ready(self.process)
        self.tags_root = Path(root).resolve()
        self.path = self.tags_root / source
        if tags.key(source).removesuffix('.scenario') != tags.key(self.expected[1][0]):
            raise PendingEdit('The wetness draft belongs to a different scenario.')
        self.bindings = {}
        self.scratch = None
        self.airprobe_names = {'': 0}
        self.lighting_refresh_pending = False
        self.restore_lighting_refresh = False

    def definition(self, mask):
        p = self.process
        root, guards = lightmap_binding(self, mask.lightmap)
        rows, checked = self.block(root + 4, 32, 32)
        guards.extend(checked)
        if mask.bsp_index >= len(rows):
            raise PendingEdit('The selected BSP has no loaded lightmap binding.')
        reference = rows[mask.bsp_index] + 16
        raw = p.read(reference, 16)
        datum = struct.unpack_from('<I', raw, 12)[0]
        root, checked = tag_address(self, datum, mask.data, tag_group=WETNESS,
                                     suffix='.scenario_wetness_bsp_data', label='wetness data')
        guards.extend(checked)
        guards.append((reference, raw))
        checksums = p.read(root + 4, 8)
        if struct.unpack('<ii', checksums) != (mask.structure_checksum, mask.lightmap_checksum):
            raise PendingEdit('Sapien’s wetness mask was built for different geometry.')
        guards.append((root + 4, checksums))
        at = root + BITMAP_REFERENCE
        raw = p.read(at, 16)
        if mask.bitmap and struct.unpack_from('<I', raw)[0] != BITMAP:
            raise PendingEdit('Sapien’s wetness data has no bitmap reference.')
        return at, raw, guards

    def probe_writes(self, address, mask, previous, desired):
        p = self.process
        root = address - BITMAP_REFERENCE
        start, length, guards = self.block_data(root + PROBE_ROWS, 1, 1 << 20)
        if length != len(desired) or len(previous) != length:
            raise PendingEdit('The loaded wetness probe count differs from the tag.')
        instances, count, checked = self.block_data(root + INSTANCE_OFFSETS, 8, 1 << 20)
        guards.extend(checked)
        if count != len(mask.instance_offsets):
            raise PendingEdit('The loaded wetness instance count differs from the tag.')
        raw = p.read(instances, 8 * count)
        if tuple((offset, bool(single)) for offset, single in struct.iter_unpack('<iB3x', raw)) != mask.instance_offsets:
            raise PendingEdit('The loaded wetness instance bindings differ from the tag.')
        guards.append((instances, raw))
        current = p.read(start, length)
        if current != previous:
            raise PendingEdit('Sapien’s wetness probes changed. Reload Live View before editing.')
        guards.append((start, current))
        writes = [(start + first, before, after) for first in range(0, length, 64)
                  if (before := current[first:first+64]) != (after := desired[first:first+64])]
        return guards, writes

    def airprobe_writes(self, address, mask, previous, desired, offset, deadline):
        from .sapien_ai_tree import intern_strings

        layout = mask.airprobes
        changes = tuple((i, old, new) for i, (old, new) in enumerate(zip(previous.words, desired, strict=True)) if old != new)
        slots = tuple(i * 32 + j for i, old, new in changes for j in range(32) if (old ^ new) & (1 << j))
        if any(i >= len(layout.rows) for i in slots):
            raise PendingEdit('The wetness bits outside the baked airprobe range changed. Reload Live View.')
        if offset != previous.airprobe_offset:
            slots = range(len(layout.rows))
        intern_strings(self.process, self.airprobe_names, (layout.rows[i].name for i in slots), self.operations, deadline)

        p = self.process
        lightmap, guards = lightmap_binding(self, mask.lightmap)
        entries, checked = self.block(lightmap + 4, 32, 32)
        guards.extend(checked)
        if mask.bsp_index >= len(entries):
            raise PendingEdit('The selected BSP has no loaded airprobe lighting binding.')
        ref = p.read(entries[mask.bsp_index], 16)
        guards.append((entries[mask.bsp_index], ref))
        datum = struct.unpack_from('<I', ref, 12)[0]
        lighting, checked = tag_address(self, datum, layout.lighting, tag_group=LIGHTMAP_BSP,
                                       suffix='.scenario_lightmap_bsp_data', label='baked airprobe lighting')
        guards.extend(checked)
        points, count, checked = self.block_data(lighting + LIGHTMAP_AIRPROBES, AIRPROBE_STRIDE, 1 << 16)
        guards.extend(checked)
        if count != len(layout.rows):
            raise PendingEdit('The loaded baked airprobe count differs from the tag. Reload Live View.')
        for i in slots:
            point = layout.rows[i]
            at = points + AIRPROBE_STRIDE * i
            raw = p.read(at, 16)
            name = struct.unpack_from('<I', raw, 12)[0]
            if (raw[:12] != struct.pack('<3f', *point.position)
                    or name != self.airprobe_names[point.name] and (point.name or name != 0xffffffff)):
                raise PendingEdit('A loaded baked airprobe differs from the tag. Reload Live View.')
            guards.append((at, raw))

        root = address - BITMAP_REFERENCE
        offset_at = root + AIRPROBE_OFFSET
        old_offset = struct.pack('<i', previous.airprobe_offset)
        if p.read(offset_at, 4) != old_offset:
            raise PendingEdit('The loaded wetness airprobe offset differs from the tag. Reload Live View.')
        guards.append((offset_at, old_offset))
        start, count, checked = self.block_data(root + PROBE_WORDS, 4, 1 << 20)
        guards.extend(checked)
        prefix = struct.pack(f'<{len(previous.words)}I', *previous.words)
        if count != layout.word_count or p.read(start, len(prefix)) != prefix:
            raise PendingEdit('The loaded packed airprobe exposure differs from the tag. Reload Live View.')
        guards.append((start, prefix))
        writes = [(start + i * 4, struct.pack('<I', old), struct.pack('<I', new)) for i, old, new in changes]
        if offset != previous.airprobe_offset:
            writes.append((offset_at, old_offset, struct.pack('<i', offset)))
        return guards, writes

    def texture_handle(self, datum, deadline, guards=()):
        p = self.process
        scratch = p.sapien_sync_callback + native.SCRATCH + 0xb00
        p.write(scratch, b'\xff' * 8)
        bound, = self.operations([(56, datum, 0, scratch, 0)], deadline, guards)
        handle = struct.unpack('<Q', p.read(scratch, 8))[0]
        if not bound or handle in (0, 0xffffffffffffffff):
            raise PendingEdit('Sapien did not create a renderer wetness texture.')
        return handle

    def verify_texture(self, path, datum, mask, deadline, payload=None, samples=()):
        p = self.process
        root, guards = tag_address(self, datum, path, tag_group=BITMAP, suffix='.bitmap', label='wetness bitmap')
        rows, checked = self.block(root + BITMAPS, 0x38, 4)
        guards.extend(checked)
        if len(rows) != 1:
            raise PendingEdit('Sapien’s wetness atlas has a different image count.')
        info = p.read(rows[0], 0x38)
        fmt = FORMATS['a8r8g8b8' if payload is not None else mask.format]
        if (struct.unpack_from('<HHB', info) != (mask.width, mask.height, 1)
                or struct.unpack_from('<H', info, 8)[0] != fmt):
            raise PendingEdit('Sapien did not load a matching renderer wetness texture.')
        # Loaded tags can use an interleaved resource. Ask the same getter
        # the wetness shader calls instead of assuming an inline texture ID.
        guards.append((rows[0], info[:12]))
        self.texture_handle(datum, deadline, guards)
        # The loaded texture can live in an interleaved resource with no inline
        # tag pixel data. Check a bounded set of bits through Reach's sampler.
        indices = tuple(dict.fromkeys((0, 1, 2, 3, *(sample for sample, _ in samples[:1] + samples[-1:]))))
        scratch = p.sapien_sync_callback + native.SCRATCH + 0xb10
        p.write(scratch, struct.pack('<7I', BITMAP, 0, 0, datum, 0, 0, 0))
        sampled = self.operations([(57, scratch, scratch + 16, index, 0) for index in indices], deadline, guards)
        if payload is None:
            red = mask.pixels()[:, :, 0].ravel()
            expected = [red[index // 4] & (1 << (index % 4)) for index in indices]
        else:
            expected = [payload[index // 4 * 4 + 2] & (1 << (index % 4)) for index in indices]
        if sampled != [0x3f800000 if bit else 0 for bit in expected]:
            raise PendingEdit('Sapien still has an older wetness atlas. Retry the preview.')
        return guards

    def operations(self, jobs, deadline, guards=()):
        guard = self.root, self.process.read(self.root, 2)
        return native.exchange(self.session, self.expected, (guard, *guards), (), deadline, operations=jobs)

    def preview_handle(self, path, datum, deadline, previous=None):
        ready_by = min(deadline, monotonic() + 2.)
        while True:
            try:
                _, guards = tag_address(self, datum, path, tag_group=BITMAP, suffix='.bitmap', label='wetness preview')
                handle = self.texture_handle(datum, deadline, guards)
                if handle != previous:
                    return handle
                raise PendingEdit('Sapien has not refreshed the staged wetness texture. Retry the preview.')
            except (native.DataChanged, PendingEdit):
                if monotonic() >= ready_by:
                    raise
                # The command can return while Sapien is still replacing the
                # tag's data token. Wait for that reload instead of starting it again.
                sleep(.03)

    def load_private(self, client, mask, tag, slot, deadline):
        if self.scratch is None:
            self.scratch = TemporaryDirectory(prefix='foundry_wetness_', dir=self.tags_root, ignore_cleanup_errors=True)
        full = Path(self.scratch.name) / f'{mask.bsp_index}_{slot}.bitmap'
        relative = full.relative_to(self.tags_root).as_posix()
        scratch = self.process.sapien_sync_callback + native.SCRATCH + 0x800
        source = str(PureWindowsPath(relative).with_suffix(''))
        self.process.write(scratch, source.encode('ascii') + b'\0')
        datum, = self.operations([(10, BITMAP, scratch, 0, 0)], deadline)
        prior_handle = None if datum == 0xffffffff else self.preview_handle(relative, datum, deadline)
        tag.write_atomic(full)
        if datum == 0xffffffff:
            datum, = self.operations([(8, BITMAP, scratch, 0, 0)], deadline)
        else:
            # Replace the inactive atlas with the engine's own texture reload.
            # The visible atlas stays resident until its replacement is ready.
            client.request(f'(tag_reload_force "{source}.bitmap")', max(.001, deadline - monotonic()))
        self.check()
        if datum == 0xffffffff:
            raise PendingEdit('Sapien could not load the staged wetness texture.')
        self.preview_handle(relative, datum, deadline, prior_handle)
        return relative, datum

    def apply(self, client, bsps, edits, reads, deadline):
        # Native resource replacement can invalidate a tag table guard between
        # sampling and commit. A rejected guard leaves the visible mask intact.
        for attempt in range(3):
            try:
                return self.publish(client, bsps, edits, reads, deadline)
            except native.DataChanged:
                if attempt == 2:
                    raise

    def refresh_airprobe_lighting(self, client, deadline):
        def request(expression):
            self.check()
            return client.request(expression, max(.001, deadline - monotonic())).value

        def restore():
            if request(f'(set {LIGHTING_REFRESH} false)') is not False:
                raise PendingEdit('Sapien did not restore its object lighting debug setting. Retry Wetness Sync.')
            self.restore_lighting_refresh = False

        if self.restore_lighting_refresh:
            restore()
        if deadline - monotonic() < .6:
            raise PendingEdit('Retry Wetness Sync to refresh the updated object lighting.')
        refresh = request(LIGHTING_REFRESH)
        if type(refresh) != bool:
            raise PendingEdit('Sapien did not report its object lighting debug setting. Retry Wetness Sync.')
        if not refresh:
            # Keep the flag set briefly while Reach refreshes existing object lighting.
            self.restore_lighting_refresh = True
            try:
                if request(f'(set {LIGHTING_REFRESH} true)') is not True:
                    raise PendingEdit('Sapien did not refresh its object lighting. Retry Wetness Sync.')
                sleep(min(.25, max(0., deadline - monotonic() - .2)))
            finally:
                restore()
        self.lighting_refresh_pending = False

    def publish(self, client, bsps, edits, reads, deadline):
        self.check()
        by_bsp = {edit.bsp: edit for edit in edits}
        staged, completed = [], []
        guards, writes = [], []
        refresh_lighting = False
        with transaction(reads), read_only_tags(), ScenarioDocument(self.path, tags_root=self.tags_root,
                                                                   game='reach', must_exist=True) as document:
            for bsp in bsps:
                edit = by_bsp.get(bsp)
                previous = self.bindings.get(bsp)
                with_airprobes = bool(edit and edit.edits_airprobes or previous and previous.airprobes)
                mask, _, _, _, bitmap = tags.read_bound(document, bsp, with_airprobes=with_airprobes)
                if edit:
                    tags.validate_edit(mask, edit)
                _, reference, _ = self.definition(mask)
                stamp = bytes.fromhex(mask.stamp)
                if previous is None or with_airprobes and not previous.airprobes:
                    loaded = mask
                    if reads:
                        with transaction():
                            loaded, _, _, _, _ = tags.read_bound(document, bsp, with_airprobes=with_airprobes)
                    if previous is None:
                        if loaded.bitmap:
                            owner = struct.unpack_from('<I', reference, 12)[0]
                            self.verify_texture(loaded.bitmap, owner, loaded, deadline)
                        live_stamp = bytes.fromhex(loaded.stamp)
                        previous = Binding(reference, live_stamp, loaded.layout, reference, live_stamp, loaded.probes)
                    if with_airprobes:
                        previous = replace(previous, airprobes=replace(loaded.airprobes, offset=0).stamp,
                                           words=loaded.airprobes.words, airprobe_offset=loaded.airprobes.offset)
                if (reference != previous.active or mask.layout != previous.layout
                        or with_airprobes and replace(mask.airprobes, offset=0).stamp != previous.airprobes):
                    raise PendingEdit('The Sapien wetness binding changed. Reload Live View before painting.')
                samples = edit.samples if edit else ()
                probes, words = tags.probe_targets(mask, edit)
                offset = tags.airprobe_offset(mask.airprobes, edit.airprobes_enabled if edit else None)
                payload = tags.paint_bitmap(mask, bitmap, samples) if samples or stamp != previous.stamp else None
                desired = sha256(payload).digest() if payload is not None else stamp
                if (desired == previous.desired and probes == previous.probes and words == previous.words
                        and offset == previous.airprobe_offset):
                    continue
                if desired == previous.desired:
                    target, texture_path, slot = previous.active, None, previous.slot
                elif payload is None:
                    target = previous.original
                    texture_path = mask.bitmap
                    slot = -1
                else:
                    slot = 0 if previous.slot != 0 else 1
                    texture_path, datum = self.load_private(client, mask, bitmap, slot, deadline)
                    target = previous.original[:12] + struct.pack('<I', datum)
                staged.append((mask, samples, previous, target, texture_path, payload, desired, probes, words, offset, slot))
            # Loading or refreshing the private textures can move tag tables.
            # Collect all commit addresses and guards after the loads finish.
            for mask, samples, previous, target, texture_path, payload, desired, probes, words, offset, slot in staged:
                at, reference, checked = self.definition(mask)
                if reference != previous.active:
                    raise PendingEdit('The Sapien wetness binding changed while staging the preview.')
                guards.extend(checked)
                if texture_path is not None:
                    datum = struct.unpack_from('<I', target, 12)[0]
                    guards.extend(self.verify_texture(texture_path, datum, mask, deadline, payload, samples))
                    writes.append((at, reference, target))
                offset_changed = offset != previous.airprobe_offset
                refresh_lighting |= offset_changed or (offset == 0 and words != previous.words)
                if probes != previous.probes or offset_changed:
                    verified, changes = self.probe_writes(at, mask, previous.probes, probes)
                    guards.extend(verified)
                    writes.extend(changes)
                if words != previous.words or offset_changed:
                    verified, changes = self.airprobe_writes(at, mask, previous, words, offset, deadline)
                    guards.extend(verified)
                    writes.extend(changes)
                completed.append((mask.bsp, replace(previous, active=target, desired=desired,
                                                    probes=probes, words=words, airprobe_offset=offset, slot=slot)))
        if writes:
            native.exchange(self.session, self.expected, guards, writes, deadline)
            self.bindings.update(completed)
            self.lighting_refresh_pending |= refresh_lighting
        if self.lighting_refresh_pending or self.restore_lighting_refresh:
            try:
                self.refresh_airprobe_lighting(client, deadline)
            except TimeoutError as exc:
                self.check()
                raise PendingEdit('Retry Wetness Sync to finish refreshing object lighting.') from exc
        return 'Wetness masks are updated in Sapien.' if writes else ''
