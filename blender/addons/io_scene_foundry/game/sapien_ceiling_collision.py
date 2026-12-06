"""Preview compiled Reach ceiling collision using engine-owned structure designs."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PureWindowsPath
import struct
from tempfile import TemporaryDirectory

from . import sapien_sync_native as native
from .object_transform import key
from .sapien_authoring import Memory, root_layout
from .sapien_clusters import reference_name, tag_address
from .sapien_objective_tree import PendingEdit
from .sapien_staging import Arena
from ..tags import scenario_boundaries as boundaries
from ..tags import structure_ceiling_edit as edit
from ..tags.backend import TagDocument, read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_save_history import read_bytes, transaction
from ..tags.scenario_structure_inspection import dependency_path


DESIGN = 0x73646474
SUFFIX = '.structure_design'
CEILING_ROWS = 0x40
MOPP_ROWS = 0x34
DESIGN_VARIANT_OVERRIDE = 0x2266284


def design_rows(memory):
    offset, stride = root_layout()['structure designs']
    if (offset, stride) != (0x5c, 32):
        raise PendingEdit('Unverified Reach structure design reference layout.')
    return memory.block(memory.root + offset, stride, 128)


def active_variants(memory, rows, guards, deadline):
    # The selector considers the seam references and the design-variant override.
    seam_refs = memory.root + 0x68
    override = memory.process.base + DESIGN_VARIANT_OVERRIDE
    guards.extend((address, memory.process.read(address, size)) for address, size in ((seam_refs, 32), (override, 4)))
    for start in range(0, len(rows), 64):
        slots = native.exchange(memory.session, memory.expected, guards, (), deadline, operations=[
            (native.ACTIVE_CEILING_DESIGN, memory.root, index, address, 0)
            for index, address in rows[start:start + 64]
        ])
        if any(slot not in (0, 16) for slot in slots):
            raise PendingEdit('Sapien returned an unknown structure design reference.')
        yield from slots


def inspect_variant(session, source, index, paths, deadline):
    memory = Memory(session)
    if key(source).removesuffix('.scenario') != key(memory.expected[1][0]):
        raise PendingEdit('Sapien is running a different scenario.')
    rows, guards = design_rows(memory)
    if not 0 <= index < len(rows):
        raise PendingEdit('This structure design slot is missing in Sapien.')
    address = rows[index]
    pair = memory.process.read(address, 32)
    guards.append((address, pair))
    for slot, path in zip((0, 16), paths, strict=True):
        raw = pair[slot:slot + 16]
        _, _, length, _ = struct.unpack('<4I', raw)
        name = reference_name(memory, raw, guards, group=DESIGN, label='structure design') if length else ''
        if name != key(path).removesuffix(SUFFIX):
            raise PendingEdit('Sapien’s structure design references differ. Reload Live View or the BSP workspace.')
    slot, = active_variants(memory, ((index, address),), guards, deadline)
    return slot // 16, struct.unpack_from('<I', pair, slot + 12)[0] != 0xffffffff


@dataclass
class Binding:
    original: int
    active: int
    path: str


class Collision:
    def __init__(self, memory, root, source):
        self.memory = memory
        self.process = memory.process
        self.tags_root = Path(root).resolve()
        self.source = self.tags_root / source
        self.bindings = {}
        self.preview_files = None

    def targets(self, paths, deadline):
        memory, p = self.memory, self.process
        rows, guards = design_rows(memory)
        wanted = {key(path).removesuffix(SUFFIX): path for path in paths}
        found = {path: [] for path in paths}
        candidates = []
        for index, address in enumerate(rows):
            pair = p.read(address, 32)
            matches, checked = {}, []
            for slot in (0, 16):
                reference = pair[slot:slot + 16]
                group, _, length, datum = struct.unpack('<4I', reference)
                if group != DESIGN or not length:
                    continue
                name = reference_name(memory, reference, checked, group=DESIGN, label='structure design')
                if name in wanted and datum != 0xffffffff:
                    matches[slot] = (wanted[name], address + slot, datum)
            if matches:
                candidates.append((index, address, matches))
                guards.extend(((address, pair), *checked))
        if candidates:
            slots = active_variants(memory, [(index, address) for index, address, _ in candidates], guards, deadline)
            for slot, (_, _, matches) in zip(slots, candidates, strict=True):
                if slot in matches:
                    path, address, datum = matches[slot]
                    found[path].append((address, datum))
        return found, guards

    def loaded(self, path, datum):
        """Read the active native triangles and initialized Havok tree."""
        memory, p = self.memory, self.process
        root, guards = tag_address(memory, datum, path, tag_group=DESIGN, suffix=SUFFIX,
                                   label='ceiling structure design')
        rows, checked = memory.block(root + CEILING_ROWS, 20, 128)
        guards.extend(checked)
        ceilings = []
        identities = {}
        for row in rows:
            header = p.read(row, 6)
            name, kind = struct.unpack('<Ih', header)
            base, count, checked = memory.block_data(row + 8, 68, 65536)
            raw = p.read(base, count * 68) if count else b''
            guards.append((row, header))
            guards.extend(checked)
            if raw:
                guards.append((base, raw))
            points = (struct.unpack_from('<9f', raw, i * 68 + 32) for i in range(count))
            triangles = tuple((v[:3], v[3:6], v[6:]) for v in points)
            if name not in memory.strings:
                memory.load_strings()
            label = memory.text(name)
            identities[label, kind] = name, kind
            ceilings.append(edit.Ceiling(label, kind, triangles))

        trees, checked = memory.block(root + MOPP_ROWS, 96, 16)
        guards.extend(checked)
        payload = []
        for row in trees:
            origin = p.read(row + 32, 16)
            data = p.read(row + 48, 12)
            pointer, size = struct.unpack('<QI', data)
            base, count, checked = memory.block_data(row + 80, 1, 16 * 1024 * 1024)
            if not count or size != count or pointer != base:
                raise PendingEdit('Sapien has yet to initialize the ceiling collision tree.')
            code = p.read(base, count)
            guards.extend(((row + 32, origin), (row + 48, data), (base, code), *checked))
            payload.append((origin, code))
        return (tuple(ceilings), tuple(payload)), identities, guards

    def load(self, data, deadline, guards):
        if self.preview_files is None:
            self.preview_files = TemporaryDirectory(prefix='foundry_ceiling_preview_', dir=self.tags_root,
                                                     ignore_cleanup_errors=True)
        path = Path(self.preview_files.name) / (sha256(data).hexdigest() + SUFFIX)
        relative = path.relative_to(self.tags_root).as_posix()
        memory, p = self.memory, self.process
        scratch = p.sapien_sync_callback + native.SCRATCH + 0x600
        p.write(scratch, str(PureWindowsPath(relative).with_suffix('')).encode('ascii') + b'\0')
        datum, = native.exchange(memory.session, memory.expected, guards, (), deadline,
                                 operations=((10, DESIGN, scratch, 0, 0),))
        if datum == 0xffffffff:
            path.write_bytes(data)
            datum, = native.exchange(memory.session, memory.expected, guards, (), deadline,
                                     operations=((8, DESIGN, scratch, 0, 0),))
        if datum == 0xffffffff:
            raise PendingEdit('Sapien could not load the built ceiling collision.')
        return relative, datum

    def prepare(self, drafts, reads):
        with transaction(reads), read_only_tags(), ScenarioDocument(
                self.source, tags_root=self.tags_root, game='reach', must_exist=True) as scenario:
            allowed = edit.targets(scenario)
            updates = {update.path: update for update in
                       edit.stage(scenario, tuple(draft.build for draft in drafts if draft.build is not None))}
            for draft in drafts:
                path = draft.path
                if path not in allowed:
                    raise PendingEdit('The ceiling structure design is no longer referenced by this scenario.')
                with TagDocument(path, tags_root=self.tags_root, game='reach', must_exist=True) as document:
                    if draft.baseline and edit.signature(document) != draft.baseline:
                        raise PendingEdit(f'{path.name} changed on disk. Reopen its editable ceilings.')
                    if path in updates:
                        data = updates[path].data
                        document._tag = document.api.TagFile.read_from_bytes(data)
                    else:
                        data = read_bytes(path)
                    yield path.relative_to(self.tags_root).as_posix(), data, edit.collision(document), edit.signature(document)

    def protected(self, paths, reads):
        """Keep authored overrides and identities still supplied by other designs."""
        with transaction(reads), read_only_tags(), ScenarioDocument(
                self.source, tags_root=self.tags_root, game='reach', must_exist=True) as scenario:
            protected = {(row.name, row.kind) for row in boundaries.read(scenario).ceilings}
            inspected = set()
            for ref in edit.design_references(scenario):
                path = dependency_path(self.tags_root, ref.RelativePathWithExtension)
                if path in paths or path in inspected or not path.is_file():
                    continue
                inspected.add(path)
                with TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as design:
                    for item in design.block(edit.physics(design), edit.CEILINGS):
                        name = str(design.value(item, 'name') or '')
                        kind = design.required_field(item, 'type').options().current
                        protected.add((name, kind))
            return protected

    def apply(self, drafts, reads, deadline, *, overrides=(), current=lambda: True):
        for attempt in range(3):
            try:
                return self.publish(drafts, reads, deadline, overrides, current)
            except native.DataChanged:
                if attempt == 2:
                    raise

    def publish(self, drafts, reads, deadline, overrides, current_request):
        memory = self.memory
        if not current_request():
            return {}
        memory.check()
        wanted = tuple(self.prepare(drafts, reads))
        paths = tuple(path for path, _, _, _ in wanted)
        targets, guards = self.targets(paths, deadline)
        previous = set()
        identities = {}
        staged = []
        for path, data, collision, _ in wanted:
            owners = {datum for _, datum in targets[path]}
            if not owners:
                raise PendingEdit(f'{Path(path).name} is inactive in the current Sapien zone set and design variant.')
            if len(owners) != 1:
                raise PendingEdit(f'Sapien loaded multiple copies of {Path(path).name}. Reload Live View before previewing.')
            current, = owners
            binding = self.bindings.get(path) or Binding(current, current, path)
            if binding.active != current:
                raise PendingEdit('Sapien’s active ceiling design changed. Reload Live View.')
            active, active_names, _ = self.loaded(binding.path, current)
            previous.update(active_names)
            if active == collision:
                identities.update(active_names)
                continue
            original = active if binding.original == current else self.loaded(path, binding.original)[0]
            target, datum = ((path, binding.original) if original == collision
                             else self.load(data, deadline, guards))
            staged.append((path, binding, target, datum, collision))

        if staged:
            # Loading a tag can change the table and invalidate any cached addresses.
            targets, guards = self.targets(paths, deadline)
            writes = []
            for path, binding, target, datum, collision in staged:
                addresses = targets[path]
                if not addresses or any(current != binding.active for _, current in addresses):
                    raise native.DataChanged('The ceiling design changed during preview.')
                loaded, new_names, checked = self.loaded(target, datum)
                if loaded != collision:
                    raise PendingEdit('Sapien loaded different ceiling triangles or collision code.')
                identities.update(new_names)
                guards.extend(checked)
                writes.extend((at + 12, struct.pack('<I', current), struct.pack('<I', datum))
                              for at, current in addresses)
            retired = previous - identities.keys() - set(overrides)
            if retired:
                retired -= self.protected({draft.path for draft in drafts}, reads)
            arena = None
            try:
                registry = None
                if retired or identities.keys() - previous:
                    arena = Arena(memory, capacity=1)
                    registry = memory.staging.plan(identities, retired, deadline, arena)
                    if registry:
                        guards.extend((*registry.guards, *arena.guards))
                        writes.extend(registry.writes)
                if not current_request():
                    return {}
                native.exchange(memory.session, memory.expected, guards, writes, deadline)
                if registry:
                    arena.published(registry.replacement, registry.original)
                    memory.staging.enabled = registry.enabled
                for path, binding, target, datum, _ in staged:
                    self.bindings[path] = Binding(binding.original, datum, target)
            finally:
                if arena:
                    arena.close(deadline)

        return {path: revision for path, _, _, revision in wanted}
