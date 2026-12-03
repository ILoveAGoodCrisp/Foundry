"""Blender-owned trigger definitions and engine-thread collision rebuilding."""
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
import struct
import time
from typing import Callable

from .sapien_authoring import Memory, root_layout, editor_folder_guards
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from ..tags import scenario_volumes as tags
from ..tags import scenario_trigger_anchors as anchors
from ..tags.scenario_ai import block
from ..tags.scenario_markers import editor_folder_table, folder_chain

DEFINITION = 'scenario_trigger_volume_struct'
DERIVED = {'trigger volumes', 'zone set switch trigger volumes', 'scenario kill triggers',
           'scenario safe zone triggers', 'scenario requisition triggers', 'scenario location name triggers',
           'scenario trigger volumes mopp code'}


@dataclass(frozen=True)
class Edit:
    revision: str
    entries: tuple
    volumes: tuple

    def pending_changes(self):
        present = {key for key, _ in self.volumes}
        return (tuple(shape for _, shape in self.volumes),
                tuple(index for key, index in self.entries if index >= 0 and key not in present))


@dataclass(frozen=True)
class ZonePublication:
    catalog: object
    renamed: dict
    retired: frozenset
    guards: list
    writes: list
    refresh_designers: bool
    activate_zone: int | None
    committed: Callable[[], None]


class AnchorPending(PendingEdit):
    """A placement or trigger change needs its counterpart first."""


def live_folder_slots(owner, document, requested):
    """Resolve saved folders in Sapien's potentially compacted split-resource namespace."""
    if not requested:
        return {}, []
    folders = editor_folder_table(document)
    try:
        return {slot: slot for slot in requested}, editor_folder_guards(owner, document, folders, requested)
    except PendingEdit:
        offset, stride = root_layout()['editor folders']
        if stride != 260:
            raise
    addresses, guards = owner.block(owner.root + offset, stride, 32767)
    raw = owner.process.read(addresses[0], stride * len(addresses)) if addresses else b''
    names = {}
    for i in range(len(addresses)):
        at = i * stride
        parent = struct.unpack_from('<i', raw, at)[0]
        name = raw[at+4:at+stride].split(b'\0', 1)[0]
        names.setdefault((parent, name), []).append(i)
    saved = block(document.tag.root(), 'editor folders')
    slots, guarded = {}, set()
    for slot in requested:
        parent = -1
        for index, _ in folder_chain(folders, slot):
            name = bytes(saved[index].raw[4:]).split(b'\0', 1)[0]
            choices = names.get((parent, name), ())
            if len(choices) != 1:
                raise PendingEdit('The trigger editor folder is missing or ambiguous in Sapien. Reload Live View.')
            parent = choices[0]
            if parent not in guarded:
                length = min(stride, 5 + len(name))
                data = raw[parent*stride:parent*stride+length]
                guards.extend((addresses[parent]+i, data[i:i+64]) for i in range(0, len(data), 64))
                guarded.add(parent)
        slots[slot] = parent
    return slots, guards


def read_volume_node(owner, address, guards):
    raw = owner.process.read(address, 124)
    node = tree.Node(DEFINITION, bytearray(raw), address=address)
    # Sapien replaces the generated triangles and bounds during zone loads.
    # Guard the authored header, shape, outline and editor folder instead.
    guards.extend(((address, raw[:64]), (address+64, raw[64:80]), (address+122, raw[122:])))
    rows, points_guards = owner.block(address+68, 20, 65536)
    guards.extend(points_guards)
    node.children[('sector points',)] = [tree.read(owner, at, 'trigger_volume_point_block', guards) for at in rows]
    # The engine postprocess fills these after publishing the authored rows.
    node.children[('runtime triangles',)] = []
    return node


def guard_unbound_replacement(placements, desired, changed):
    """Keep named attachments intact even if the trigger writer could not bind."""
    slots = set()
    for identity in changed:
        old, new = placements.model.get(identity), desired.get(identity)
        if old is not None and identity in placements.name_slots and (
                new is None or not new.unique_name or new.definition.casefold() != old.definition.casefold()):
            slots.add(placements.name_slots[identity])
    if not slots:
        return
    offset, stride = root_layout()[tags.BLOCK]
    addresses, _ = placements.block(placements.root + offset, stride, 1024)
    for address in addresses:
        slot, node = struct.unpack('<h2xI', placements.process.read(address + 4, 8))
        if slot in slots and node:
            raise PendingEdit('Resolve the pending trigger volumes and reopen Live View before replacing or deleting their anchor.')


class Triggers(Memory):
    def __init__(self, session, tags_root, source, objectives, deadline=None):
        super().__init__(session)
        native.require_ready(self.process)
        if Path(source).as_posix().removesuffix('.scenario').casefold() != self.expected[1][0].replace('\\', '/').casefold():
            raise ValueError('Trigger volumes belong to another scenario')
        from ..tags.scenario import ScenarioDocument
        from ..tags.backend import read_only_tags
        with read_only_tags():
            self.document = ScenarioDocument(Path(tags_root)/source, tags_root=tags_root, game='reach', must_exist=True)
            resource, _ = tags.trigger_resource(self.document)
            tags.verify_resource(self.document, resource)
            revision = tags.volume_revision(self.document, resource)
        self.layout, self.objectives = Layout(), objectives
        self.live_ids = [f'{revision}:v:{i}' for i in range(len(block(self.document.tag.root(), tags.BLOCK)))]
        self.baselines = {revision: (self.document.tag.write_to_bytes(), self.live_ids[:])}
        self.saved_slots = {revision.split(':', 2)[1]: tuple(self.live_ids)}
        self.origins = {}
        self.aliases = {}
        self.accepted = None
        self.references = References(self)
        self.capture()
        loaded = [tree.from_tag(self.layout, r, DEFINITION) for r in block(self.document.tag.root(), tags.BLOCK)]
        different = [i for i, (a, b, row) in enumerate(zip(self.nodes, loaded, block(self.document.tag.root(), tags.BLOCK)))
                     if tags.is_world_volume(self.document, row) and authored(a) != authored(b)]
        if different or len(loaded) != len(self.nodes):
            raise ValueError(f'Loaded Sapien trigger geometry differs from the tag at rows {different}; reload Live View')
        self.original_folders = {key: (struct.unpack_from('<h', saved.raw, 122)[0],
                                       struct.unpack_from('<h', live.raw, 122)[0])
                                 for key, saved, live in zip(self.live_ids, loaded, self.nodes)}
        self.staging = object.__new__(tree.Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        self.names = [self.document.value(r, 'name') for r in block(self.document.tag.root(), tags.BLOCK)]
        self.anchor_nodes = [self.document.value(r, 'node name') or '' for r in block(self.document.tag.root(), tags.BLOCK)]
        self.staging.intern(self.names + self.anchor_nodes, deadline if deadline is not None else time.monotonic()+10)
        if any(self.staging.strings[name] != struct.unpack_from('<I', n.raw)[0] for name, n in zip(self.names, self.nodes)):
            raise ValueError('Loaded Sapien trigger names differ from the saved tag; reload Live View')
        rows = block(self.document.tag.root(), tags.BLOCK)
        if any((self.document.value(row, 'object name'), self.staging.strings[name])
               != struct.unpack_from('<h2xI', node.raw, 4)
               for row, node, name in zip(rows, self.nodes, self.anchor_nodes, strict=True) if name):
            raise ValueError('Loaded Sapien trigger attachments differ from the saved tag; reload Live View')

    def live_anchors(self, placements, desired, deadline):
        identities = {shape.anchor.identifier for shape in desired.values() if shape.anchor is not None}
        if not identities:
            return None, []
        if placements is None:
            raise AnchorPending('Wait for the scenario object placements to sync before attaching triggers.')
        targets = {key: anchors.Target(placements.name_slots[key], point.name, point.definition)
                   for key in identities if (point := placements.model.get(key)) and point.unique_name
                   and key in placements.name_slots}
        if targets.keys() != identities:
            raise AnchorPending('Name and sync each trigger anchor object before applying the attachment.')
        self.staging.intern([target.name for target in targets.values()], deadline)
        offset, stride = root_layout()['object names']
        names, guards = self.block(self.root + offset, stride, 2048)
        for target in targets.values():
            if not 0 <= target.slot < len(names):
                raise PendingEdit('Sapien has not published the trigger anchor name slots yet.')
            address = names[target.slot]
            raw = self.process.read(address, stride)
            if struct.unpack_from('<I', raw)[0] != self.staging.strings[target.name]:
                raise PendingEdit('Sapien changed a trigger anchor name slot. Recheck Object Sync.')
            guards.append((address, raw))
        return anchors.Resolver(self.document, targets), guards

    def placement_rebinds(self, placements, desired, changed):
        ids = {slot: key for key, slot in placements.name_slots.items() if key in changed}
        if not ids:
            return (), ()
        remapped = []
        resolved = {}
        resolver = anchors.Resolver(self.document, {key: anchors.Target(slot, target.name, target.definition)
                                     for slot, key in ids.items() if (target := desired.get(key)) and target.unique_name})
        for ordinal, (title, node, row) in enumerate(zip(self.names, self.anchor_nodes, self.nodes, strict=True)):
            slot, index = struct.unpack_from('<2h', row.raw, 4)
            if not node or (identity := ids.get(slot)) is None:
                continue
            previous, updated = placements.model.get(identity), desired.get(identity)
            if previous is None:
                continue
            if updated is None or not updated.unique_name:
                raise AnchorPending(f'Trigger {title!r} uses {previous.name!r}. Detach or retarget the trigger first.')
            if previous.definition.casefold() != updated.definition.casefold():
                anchor = anchors.Anchor(identity, node)
                try:
                    if anchor not in resolved:
                        _, resolved[anchor] = resolver.resolve(anchor)
                except (OSError, ValueError, RuntimeError) as exc:
                    raise AnchorPending(f'Trigger {title!r} requires model node {node!r}. Detach or retarget the trigger first.') from exc
                if resolved[anchor] != index:
                    remapped.append((ordinal, row, struct.pack('<h', resolved[anchor])))
        if not remapped:
            return (), ()
        addresses, guards = self.block(self.root+0x280, 124, 1024)
        writes = []
        for ordinal, row, replacement in remapped:
            if ordinal >= len(addresses) or addresses[ordinal] != row.address:
                raise PendingEdit('Sapien changed the trigger layout. Recheck Trigger Sync before replacing the object.')
            guards.append((row.address, bytes(row.raw[:12])))
            writes.append((row.address+6, bytes(row.raw[6:8]), replacement))
        return writes, guards

    def preview_frames(self, placements, requested, deadline):
        """Sample only the native node frames used by the visible authored hulls."""
        from .sapien_reference_frames import sample
        from ..scenario_object_identity import ObjectIdentifier
        from ..tags.scenario_reference_frames import Frame

        bindings = {}
        for node, row in zip(self.anchor_nodes, self.nodes, strict=True):
            slot, index = struct.unpack_from('<2h', row.raw, 4)
            if node and slot >= 0 and index >= 0:
                key = slot, node
                bindings[key] = index if bindings.get(key, index) == index else -1
        frames = {}
        for anchor in requested:
            slot = placements.name_slots.get(anchor.identifier, -1)
            if (index := bindings.get((slot, anchor.node), -1)) >= 0 and anchor.identifier in placements.model:
                identity = ObjectIdentifier.decode(placements.live_id(anchor.identifier).hex())
                # Axis 2 with its sign bit set uses native X, Y and Z in order.
                frames[anchor] = Frame(identity, index, 2, True)
        result = sample(self.session, self.expected, frames.values(), deadline)
        return {anchor: result[frame] for anchor, frame in frames.items() if frame in result}

    def capture(self):
        rows, guards = self.block(self.root+0x280, 124, 1024)
        self.nodes = [read_volume_node(self, at, guards) for at in rows]
        self.guards = list(dict(guards).items())
        self.origins.update({k: deepcopy(n) for k, n in zip(self.live_ids, self.nodes)})

    def baseline(self, edit):
        if edit.revision not in self.baselines:
            from ..tags.scenario import ScenarioDocument
            from ..tags.backend import read_only_tags
            with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root, game='reach', must_exist=True) as doc:
                resource, _ = tags.trigger_resource(doc)
                tags.verify_resource(doc, resource)
                if tags.volume_revision(doc, resource) != edit.revision:
                    raise PendingEdit('Trigger volumes changed on disk; re-import them before syncing')
                entries = dict(edit.entries)
                by_index = {i: self.aliases.get(k, k) for k, i in entries.items() if i >= 0}
                ids = [by_index.get(i, f'{edit.revision}:v:{i}') for i in range(len(block(doc.tag.root(), tags.BLOCK)))]
                # Only a Save of this draft may introduce a new namespace.
                if any(k not in self.origins and not k.startswith('new:') for k in by_index.values()):
                    raise PendingEdit('Saved trigger identities differ from this live session')
                self.baselines[edit.revision] = doc.tag.write_to_bytes(), ids
                self.saved_slots[edit.revision.split(':', 2)[1]] = tuple(ids)
        data, ids = self.baselines[edit.revision]
        doc = copy(self.document); doc._tag = doc.api.TagFile.read_from_bytes(data)
        return doc, ids[:]

    def apply(self, edit, deadline, *, placements=None, zone_update=None):
        self.check()
        native.require_ready(self.process)
        if edit == self.accepted and zone_update is None: return ''
        doc, ids = self.baseline(edit)
        if hasattr(self, 'zone_sets'):
            self.zone_sets.patch_trigger_document(doc, ids, catalog=zone_update.catalog if zone_update else None)
        entries = dict(edit.entries)
        indices = [i for i in entries.values() if i >= 0]
        if len(indices) != len(set(indices)) or any(i >= len(ids) for i in indices):
            raise PendingEdit('Duplicate or missing saved trigger identity')
        # A .blend retains its stable marker IDs after Save and across engine
        # restarts. Bind those IDs to the loaded baseline by saved row, instead
        # of mistaking them for new volumes when the revision hash changes.
        keys_for = {k: ids[i] if i >= 0 else self.aliases.get(k, k) for k, i in entries.items()}
        if any(k not in entries or shape.index != entries[k] for k, shape in edit.volumes):
            raise PendingEdit('Trigger markers and their saved identities differ; re-import volumes')
        managed = {keys_for[k]: i for k, i in entries.items()}
        pairs = tuple((keys_for[k], shape) for k, shape in edit.volumes)
        desired = dict(pairs)
        if len(desired) != len(edit.volumes): raise PendingEdit('Duplicate live trigger identity')
        missing = {i for i, k in enumerate(ids) if k in managed and k not in desired}
        shapes = [replace(shape, index=ids.index(k) if k in ids else -1) for k, shape in pairs]
        try:
            # Object editing may have saved new editor folders since the trigger baseline.
            requested = {shape.folder for shape in shapes if shape.folder}
            if requested:
                folders = editor_folder_table(doc)
                if any(chain[-1][0] >= len(folders) or folder_chain(folders, chain[-1][0]) != chain for chain in requested):
                    from ..tags.scenario import ScenarioDocument
                    from ..tags.backend import read_only_tags
                    with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root,
                                                            game='reach', must_exist=True) as saved:
                        block(doc.tag.root(), 'editor folders').copy_from(block(saved.tag.root(), 'editor folders'))
            if zone_update is not None:
                zones = tuple(row.name for row in zone_update.catalog.sets)
                for key, shape in pairs:
                    if key in zone_update.renamed:
                        tags.behaviour.validate(shape.name, zones)
            resolver, anchor_guards = self.live_anchors(placements, desired, deadline)
            tags.stage_boxes(doc, None, tags.volume_revision(doc, None), shapes, missing, live_anchors=resolver)
        except PendingEdit:
            raise
        except (ValueError, IndexError, KeyError) as exc: raise PendingEdit(str(exc)) from exc
        keys = [k for i, k in enumerate(ids) if i not in missing] + [k for k in desired if k not in ids]
        self.check()
        # Preserve native hidden fields; replace only editable geometry/name.
        nodes = []
        names = [doc.value(r, 'name') for r in block(doc.tag.root(), tags.BLOCK)]
        anchor_nodes = []
        folder_targets, original_slots = [], {}
        old_anchors = dict(zip(self.live_ids, self.anchor_nodes))
        for key, row in zip(keys, block(doc.tag.root(), tags.BLOCK)):
            old = self.origins.get(key)
            node = deepcopy(old) if old else tree.from_tag(self.layout, row, DEFINITION)
            if key in desired:
                tree.set_fields(self.layout, node, row, ('name', 'type', 'forward', 'up', 'position', 'extents', 'z sink',
                                                         'object name', 'runtime node index', 'node name'))
                if old: node.children[('sector points',)] = [tree.from_tag(self.layout, r, 'trigger_volume_point_block') for r in block(row, 'sector points')]
                target = doc.value(row, 'editor folder')
                original = self.original_folders.get(key)
                selection = desired[key].folder
                if original and (selection is None or target == original[0]):
                    target = original[1]
                    if original[0] >= 0 and old and struct.unpack_from('<h', old.raw, 122)[0] != target:
                        original_slots[key] = original
                else:
                    if original and original[0] != original[1]:
                        if min(original) < 0:
                            raise PendingEdit('The trigger’s original editor folder differs in Sapien. Merge Trigger Volumes and reopen Live View.')
                        original_slots[key] = original
                    if target >= 0:
                        folder_targets.append((node, target))
                struct.pack_into('<h', node.raw, 122, target)
            elif zone_update is not None and key in zone_update.renamed:
                node.strings[0] = zone_update.renamed[key]
            anchor_nodes.append(node.strings.get(8, old_anchors.get(key, '')))
            nodes.append(node)
        requested = {slot for _, slot in folder_targets} | {slot for slot, _ in original_slots.values()}
        slots, guards = live_folder_slots(self, doc, requested)
        if any(slots[slot] != native_slot for slot, native_slot in original_slots.values()):
            raise PendingEdit('The trigger’s original editor folder differs in Sapien. Merge Trigger Volumes and reopen Live View.')
        for node, slot in folder_targets:
            struct.pack_into('<h', node.raw, 122, slots[slot])
        anchor_guards.extend(guards)
        if zone_update is not None:
            names = [zone_update.renamed.get(key, name) if key not in desired else name for key, name in zip(keys, names)]
            for name in names:
                behaviour = tags.behaviour.parse(name)
                if behaviour.kind in ('PREPARE', 'COMMIT') and behaviour.zone.casefold() in zone_update.retired:
                    raise PendingEdit(f'Trigger {name} still uses the removed zone set.')
        if (keys == self.live_ids and names == self.names and anchor_nodes == self.anchor_nodes
                and all(authored(a) == authored(b) for a, b in zip(self.nodes, nodes))):
            changed_folders = [i for i, (a, b) in enumerate(zip(self.nodes, nodes)) if a.raw[122:124] != b.raw[122:124]]
            folders = [(self.nodes[i].address+122, bytes(self.nodes[i].raw[122:124]), bytes(nodes[i].raw[122:124]))
                       for i in changed_folders]
            if folders or zone_update is not None:
                if zone_update is not None:
                    guards = self.guards + anchor_guards + zone_update.guards
                else:
                    # A folder edit only needs the volume block, selected rows and folder ancestry.
                    addresses, guards = self.block(self.root + 0x280, 124, 1024)
                    guards.extend(anchor_guards)
                    for i in changed_folders:
                        before = self.nodes[i]
                        if i >= len(addresses) or before.address != addresses[i]:
                            raise PendingEdit('Sapien changed the trigger volume table. Recheck Trigger Sync.')
                        guards.extend(((before.address, bytes(before.raw[:64])),
                                       (before.address+64, bytes(before.raw[64:80]))))
                writes = folders + (zone_update.writes if zone_update else [])
                native.exchange(self.session, self.expected, guards, writes, deadline, refresh_triggers=zone_update is not None,
                                refresh_designers=zone_update is not None and zone_update.refresh_designers,
                                activate_zone=zone_update.activate_zone if zone_update else None)
            if zone_update is not None:
                zone_update.committed()
            if folders:
                # The next edit must guard the bytes just published.
                prior = dict(self.guards)
                for address, _, data in folders:
                    prior[address] = data
                self.guards = list(prior.items())
                for i in changed_folders:
                    self.nodes[i].raw[122:124] = self.origins[keys[i]].raw[122:124] = nodes[i].raw[122:124]
            self.aliases.update(keys_for)
            self.accepted = edit
            return ''
        # With unchanged indices, the scenario and compiled trigger selectors
        # still target the same volumes. Avoid guarding the live script pool
        # for an unrelated name, geometry or behaviour edit.
        refs, ref_guards = self.references.plan(keys) if keys != self.live_ids else ([], [])
        guards = list(dict(self.guards+ref_guards+anchor_guards).items())
        if len(guards)+len(refs)+3 > native.MAX_ROWS: raise PendingEdit('Too many trigger references for a live transaction')
        p = self.process
        address = self.root+0x280
        old = p.read(address, 12)
        arena = Arena(self, capacity=1)
        try:
            self.staging.intern(names, deadline)
            staged = arena.allocate(len(nodes), 124, old[8:], deadline, limit=1024)
            self.staging.fill([(staged.slot, nodes)], deadline)
            writes = [*refs, (address, old, staged.header)]
            if zone_update is not None:
                guards.extend(zone_update.guards)
                writes.extend(zone_update.writes)
            native.exchange(self.session, self.expected, [*guards, *arena.guards], writes, deadline,
                            refresh_triggers=True, refresh_designers=zone_update is not None and zone_update.refresh_designers,
                            activate_zone=zone_update.activate_zone if zone_update is not None else None)
            arena.published(staged, old)
            if zone_update is not None:
                zone_update.committed()
        finally:
            arena.close(deadline)
        try:
            self.check()
            self.live_ids = keys
            self.names = names
            self.anchor_nodes = anchor_nodes
            self.references.acknowledge(refs)
            self.capture()
        except Exception:
            p.sapien_sync_uncertain = True
            raise
        self.aliases.update(keys_for)
        self.accepted = edit
        return ''


def authored(node):
    """Exclude generated triangles/bounds, box corners and native string IDs."""
    sector = struct.unpack_from('<h', node.raw, 12)[0] == 1
    return (bytes(node.raw[4:6])+bytes(node.raw[12:0x44]),
            tuple(bytes(p.raw) for p in node.children[('sector points',)]) if sector else ())


class References:
    def __init__(self, owner):
        self.owner = owner
        self.native = {}
        self.scripts = {}
        layout = owner.layout; cache = {}
        def relevant(definition):
            if definition in cache: return cache[definition]
            cache[definition] = False
            for spec in layout.schema['structs'][definition]['fields']:
                if spec['type'].endswith('block_index') and spec.get('definition') == 'scenario_trigger_volume_block': cache[definition] = True
                elif spec['type'] == 'block' and relevant(layout.child(spec)): cache[definition] = True
                elif spec['type'] == 'struct' and relevant(spec['definition']): cache[definition] = True
            return cache[definition]
        def visit(address, definition, guards):
            for _, at, size, spec in layout.fields(definition):
                if spec['type'].endswith('block_index') and spec.get('definition') == 'scenario_trigger_volume_block':
                    raw = owner.process.read(address+at, size); i = struct.unpack('<h', raw)[0]
                    if i >= len(owner.live_ids): raise PendingEdit('A trigger selector is outside the loaded scenario')
                    self.native[address+at] = dict(key=owner.live_ids[i] if i >= 0 else None, raw=raw, guards=guards)
                elif spec['type'] == 'struct' and relevant(spec['definition']): visit(address+at, spec['definition'], guards)
                elif spec['type'] == 'block' and relevant(layout.child(spec)):
                    child = layout.child(spec)
                    rows, more = owner.block(address+at, layout.schema['structs'][child]['size'], 65536)
                    for r in rows: visit(r, child, guards+more)
        root = layout.schema['blocks'][layout.schema['block']]['struct']
        for name, at, _, spec in layout.fields(root):
            if name in DERIVED or spec['type'] != 'block' or not relevant(layout.child(spec)): continue
            child = layout.child(spec)
            rows, guards = owner.block(owner.root+at, layout.schema['structs'][child]['size'], 65536)
            for r in rows: visit(r, child, guards)

    def plan(self, ids):
        o = self.owner; p = o.process
        at = p.base+0x4770ce0; pointer = p.read(at, 8); pool = struct.unpack('<Q', pointer)[0]
        header = p.read(pool, 0x58)
        if struct.unpack_from('<Q', header, 0x20)[0] != 24 or not header[0x31]: raise ValueError('Unexpected Sapien script pool')
        count = struct.unpack_from('<I', header, 0x44)[0]; data = struct.unpack_from('<Q', header, 0x50)[0]
        if count > 65536 or data < 0x10000: raise ValueError('Invalid Sapien script pool')
        base_guards = [(at, pointer), (pool+0x20, header[0x20:0x28]), (pool+0x50, header[0x50:0x58])]
        # The syntax tag block aliases this pool and includes temporary console
        # expressions. Bit 8 pins compiled scenario nodes (m70 literals: 0x9);
        # console literals are 0x1 and may be garbage-collected next frame.
        payload = p.read(data, count*24) if count else b''; active = set()
        for i in range(count):
            raw = payload[i*24:(i+1)*24]
            salt = struct.unpack_from('<H', raw)[0]; kind, flags = struct.unpack_from('<HH', raw, 4)
            if not salt or kind != 13 or flags & 9 != 9 or flags & (4 | 16): continue
            token = data+i*24+16, raw[:16]; active.add(token)
            if token in self.scripts: continue
            index = struct.unpack_from('<h', raw, 16)[0]
            if index >= len(o.live_ids): raise PendingEdit('A compiled trigger reference is outside the scenario')
            self.scripts[token] = dict(key=o.live_ids[index] if index >= 0 else None, raw=raw[16:18])
        self.scripts = {k: v for k, v in self.scripts.items() if k in active}
        writes, guards = [], []
        for address, ref in self.native.items():
            new = struct.pack('<h', ids.index(ref['key']) if ref['key'] in ids else -1)
            guards.extend(ref['guards']); guards.append((address, ref['raw']))
            if new != ref['raw']: writes.append((address, ref['raw'], new))
        for (address, identity), ref in self.scripts.items():
            new = struct.pack('<h', ids.index(ref['key']) if ref['key'] in ids else -1)
            guards.extend(base_guards); guards.extend(((address-16, identity), (address, ref['raw'])))
            if new != ref['raw']: writes.append((address, ref['raw'], new))
        return writes, list(dict(guards).items())

    def acknowledge(self, writes):
        values = {at: raw for at, _, raw in writes}
        for address, ref in self.native.items():
            if address in values: ref['raw'] = values[address]
        for (address, _), ref in self.scripts.items():
            if address in values: ref['raw'] = values[address]
