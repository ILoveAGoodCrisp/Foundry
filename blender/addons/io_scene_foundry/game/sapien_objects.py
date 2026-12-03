"""Stable live scenario slots; disk saves may compact them independently.

Dependencies are validated and loaded before new palettes are published.
Object lifecycle calls run on
Sapien's update thread around a guarded tree swap. Unchanged runtime objects,
AI and compiled scripts are retained. Deleted slots/names are never reused.
"""
from contextlib import ExitStack
from copy import copy, deepcopy
from dataclasses import replace
from pathlib import Path
import struct

from .sapien_authoring import BSP_POSE, Memory, checked_placement_id, root_layout, same_pose_bytes
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from .object_transform import Transform, key
from . import sapien_attachments as attachments
from ..tags import scenario_object_edits as edits, scenario_objects as tags
from ..tags import scenario_map_variant_parents as forge
from ..tags.scenario_ai import block
from ..tags.scenario_markers import block_definition, editor_folder_name
from ..tags.scenario_resources import _fingerprint


def placement_snapshot(document, name, palette):
    root = document.tag.root()
    return _fingerprint(root.field(name)), _fingerprint(root.field(palette))


def properties(point):
    if point.parent_name:
        return replace(point, source_scenario='', name=point.name if point.unique_name else '')
    return replace(point, position=(), rotation=(), scale=1., source_scenario='',
                   name=point.name if point.unique_name else '')


def placement_changes(before, after):
    """Separate editor-only folder changes from placements that need recreation."""
    recreate, folders = set(), set()
    for identity in before.keys() | after.keys():
        old, new = before.get(identity), after.get(identity)
        if old is None or new is None:
            recreate.add(identity)
            continue
        previous, desired = properties(old), properties(new)
        if not edits.equal(replace(previous, editor_folder=desired.editor_folder).__dict__, desired.__dict__):
            recreate.add(identity)
        elif previous.editor_folder != desired.editor_folder:
            folders.add(identity)
    recreate = attachments.descendants(before, after, recreate)
    return recreate, folders - recreate


class Placements(Memory):
    def __init__(self, session, tags_root, source, objectives, poses):
        super().__init__(session)
        native.require_ready(self.process)
        from ..tags.scenario import ScenarioDocument
        from ..tags.backend import read_only_tags
        with read_only_tags():
            self.document = ScenarioDocument(Path(tags_root)/source, tags_root=tags_root, game='reach', must_exist=True)
        from ..tags.scenario_attachment_markers import Catalog
        self.document._attachment_catalog = Catalog(self.document)
        self.layout, self.objectives, self.poses = Layout(), objectives, poses
        self.offsets = root_layout()
        rootdef = self.layout.schema['blocks'][self.layout.schema['block']]['struct']
        self.definitions = {name: self.layout.child(spec) for name, _, _, spec in self.layout.fields(rootdef) if spec['type'] == 'block'}
        from ..tags.scenario_resource_layout import object_layouts
        self.resource_layout, self.legacy_layouts = object_layouts(self.document)
        self.initial_revision = edits.revision(self.document)
        self.baselines = {self.initial_revision: self.document.tag.write_to_bytes()}
        self.device_baselines = {}
        self.held_categories = frozenset(poses.linked_palettes)
        self.held_baselines = {name: (palette, placement_snapshot(self.document, name, palette))
                               for name, palette, *_ in tags.object_types('reach') if name in self.held_categories}
        self.structure_names = tuple(ref.ShortName if (ref := self.document.reference(row, 'structure bsp')) else ''
                                     for row in block(self.document.tag.root(), 'structure bsps'))
        rows = edits.read_placements(self.document)
        names = {i: p.name for p, _, i in rows if p.unique_name}
        if self.held_categories:
            rows = [(p, parent, i) for p, parent, i in rows if p.block not in self.held_categories]
        self.model = {p.identifier.encode(): replace(p, parent_name=names.get(parent, '')) for p, parent, _ in rows if p.identifier}
        self.name_slots = {p.identifier.encode(): i for p, _, i in rows if p.identifier and i >= 0}
        self.slots, self.nodes, self.palettes = {}, {}, {}
        self.staging = object.__new__(tree.Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        self.accepted = None
        for name, palette, *_ in tags.object_types('reach'):
            nodes, _ = self.read_block(name)
            self.nodes[name] = nodes
            if name in self.held_categories:
                continue
            if len(nodes) != len(block(self.document.tag.root(), name)): raise ValueError('Loaded scenario placements differ from the tag')
            for i, row in enumerate(block(self.document.tag.root(), name)):
                identity = tags.object_identifier(row)
                if identity is not None:
                    checked_placement_id(nodes[i].raw[60:68], identity, name, i)
                    self.slots[identity.encode()] = name, i
            at, stride = self.offsets[palette]
            addresses, guards = self.block(self.root+at, stride, 32768)
            available = {}
            for i, (row, address) in enumerate(zip(block(self.document.tag.root(), palette), addresses)):
                ref = self.document.reference(row, 'name')
                raw = self.process.read(address, 16)
                if ref is not None and struct.unpack_from('<I', raw, 12)[0] != 0xffffffff:
                    available[key(ref.RelativePathWithExtension)] = i, struct.unpack_from('<I', raw, 12)[0], guards+[(address, raw)]
            self.palettes[name] = palette, available
        for name in ('object names', 'editor folders'):
            self.nodes[name], _ = self.read_block(name)
        from .sapien_devices import Groups
        self.devices = Groups(self)
        self.folders = {editor_folder_name(self.document, i): i for i in range(len(self.nodes['editor folders']))}
        from .sapien_palettes import shared
        self.palette_loader = shared(self)
        self.palettes = self.palette_loader.available
        self.palette_loader.listeners.append(self)
        self.update_catalog()
        self.check()

    def update_catalog(self):
        self.catalog = tuple(tags.ObjectExport(name, Path(path).stem, path, (0., 0., 0.), (0., 0., 0.), 1., False,
                            {f.path: tags.authored_default(f) for f in tags.object_fields('reach', name)}, source_scenario=self.document.path)
                             for name, *_ in tags.object_types('reach') if name not in self.held_categories
                             for path in self.palettes[name][1])

    def palettes_changed(self):
        self.update_catalog()
        # A shared weapon/vehicle palette may have moved during an AI edit.
        # Refresh guards for existing objects without recreating any of them.
        self.rebind_poses()

    def matches_layout(self, stamp, revision):
        return (stamp is None or stamp == self.resource_layout
                or (isinstance(stamp, str) and stamp in self.legacy_layouts and revision == self.initial_revision))

    def read_block(self, name):
        offset, stride = self.offsets[name]
        addresses, guards = self.block(self.root+offset, stride, 32768)
        return [tree.read(self, at, self.definitions[name], guards) for at in addresses], guards

    def baseline(self, edit):
        from ..tags import scenario_devices
        stamp = (edit.revision, edit.devices.revision if edit.devices else '')
        if stamp in self.device_baselines:
            data = self.device_baselines[stamp]
        else:
            data = self.baselines.get(edit.revision)
        doc = copy(self.document)
        if data is not None: doc._tag = doc.api.TagFile.read_from_bytes(data)
        if data is None or edit.devices and scenario_devices.revision(doc) != edit.devices.revision:
            from ..tags.scenario import ScenarioDocument
            from ..tags.backend import read_only_tags
            from ..tags.scenario_resource_layout import object_layout
            with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root, game='reach', must_exist=True) as saved:
                if object_layout(saved) != self.resource_layout:
                    raise PendingEdit('Reopen Sapien Live View to match the Blender resource layout')
                if edits.revision(saved) != edit.revision or edit.devices and scenario_devices.revision(saved) != edit.devices.revision:
                    raise PendingEdit('Scenario objects or device groups changed on disk; refresh their references')
                data = saved.tag.write_to_bytes()
            doc._tag = doc.api.TagFile.read_from_bytes(data)
            self.baselines[edit.revision] = data
        self.device_baselines[stamp] = data
        return doc

    def apply(self, edit, deadline, *, physics_moves=None, edited_ids=()):
        self.check()
        if edit == self.accepted: return ''
        if any(p.identifier is None for p in edit.placements): raise PendingEdit('Assign an identity before syncing a new placement')
        doc = self.baseline(edit)
        try: edits.stage(doc, edit, check_trigger_anchors=False, check_frame_anchors=False,
                         remap_scenery_actions=False)
        except (ValueError, KeyError, IndexError, FileNotFoundError) as exc: raise PendingEdit(str(exc)) from exc
        for name, (palette, baseline) in self.held_baselines.items():
            if placement_snapshot(doc, name, palette) != baseline:
                if name in self.poses.mixed_linked:
                    raise PendingEdit(f'{name.capitalize()} is loaded from both the scenario and a linked resource. '
                                      'Use Prepare Resource Merge with Keep Main-Only Placements, then reopen Live View.')
                raise PendingEdit(f'Merge the linked {name} resource, then reopen Sapien before editing its placements')
        device_plan = self.devices.prepare(edit.devices, doc, deadline)
        rows = edits.read_placements(doc)
        names = {i: p.name for p, _, i in rows if p.unique_name}
        desired = {p.identifier.encode(): device_plan.point(replace(p, parent_name=names.get(parent, '')))
                   for p, parent, _ in rows if p.identifier and p.block not in self.held_categories}
        if self.poses.compiled_poses:
            for identity, point in desired.items():
                previous = self.model.get(identity)
                if (previous is not None and point.identifier.key in self.poses.compiled_poses
                        and not same_pose_bytes(struct.pack('<7f', *point.position, *point.rotation, point.scale),
                                                struct.pack('<7f', *previous.position, *previous.rotation, previous.scale))):
                    raise PendingEdit(f'{point.name} uses its compiled BSP pose. {BSP_POSE}')
        changed, folder_keys = placement_changes(self.model, desired)
        from . import sapien_reference_frames
        try:
            frame_guards = sapien_reference_frames.placement_guards(self, desired, changed)
        except sapien_reference_frames.PlacementAnchorPending:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise PendingEdit(str(exc)) from exc
        state = getattr(self.session, 'sapien_authoring_state', {})
        scenery_writes, scenery_guards = (), ()
        if any(self.model[k].block == 'scenery' for k in changed & self.model.keys()):
            from .sapien_performances import placement_renames
            try:
                scenery_writes, scenery_guards = placement_renames(self, desired, deadline)
            except PendingEdit:
                raise
            except ValueError as exc:
                raise PendingEdit(str(exc)) from exc
        triggers = state.get('triggers') if changed else None
        if changed and triggers is None and state.get('trigger_bind_error'):
            from .sapien_triggers import guard_unbound_replacement
            guard_unbound_replacement(self, desired, changed)
        trigger_writes, trigger_guards = triggers.placement_rebinds(self, desired, changed) if triggers else ((), ())
        if not self.devices.matches_authored and any((desired.get(k) or self.model[k]).block in
                                                   {'machines', 'controls', 'terminals'} for k in changed):
            from .sapien_devices import GROUP_LAYOUT_CHANGED
            raise PendingEdit(GROUP_LAYOUT_CHANGED)
        for point, parent, _ in rows:
            if point.identifier and point.identifier.encode() in changed and parent >= 0 and parent not in names:
                raise PendingEdit(f'{point.name}: detach this child before deleting its scenario parent')
        create_order = attachments.order(desired, changed)
        delete_order = list(reversed(attachments.order(self.model, changed)))
        if len(create_order)+len(delete_order) > native.MAX_PLACEMENTS:
            raise PendingEdit('This change exceeds the live placement limit. Save Scenario Tag and reload Live View.')
        attachments.validate_markers(self, desired, changed)
        # Transform-only edits keep the same runtime object and physics state.
        if not changed and not folder_keys and not device_plan.changed:
            self.move(desired, deadline, physics_moves=physics_moves, edited_ids=edited_ids)
            device_plan.committed()
            self.model, self.accepted = desired, edit
            return ''
        pending_palettes = self.palette_loader.prepare([(desired[k].block, desired[k].definition) for k in sorted(changed) if k in desired], deadline)
        palette_indices = {name: {path: i for i, path in enumerate(paths) if path}
                           for name, paths in self.palette_loader.paths.items()}
        lengths = {name: len(paths) for name, paths in self.palette_loader.paths.items()}
        for name, path in pending_palettes:
            if path not in palette_indices[name]:
                palette_indices[name][path] = lengths[name]; lengths[name] += 1
        nodes = self.nodes.copy()
        for name in {(desired.get(k) or self.model[k]).block for k in changed}:
            nodes[name] = deepcopy(self.nodes[name])
        nodes['editor folders'] = list(self.nodes['editor folders'])
        # Lights and ordinary placements publish to the same name table.
        # Preserve name rows published by the lighting writer since our last
        # object edit, including its retired slots.
        name_guards = []
        if changed:
            nodes['object names'], name_guards = self.read_block('object names')
        wanted_names = {desired[k].name.casefold() for k in create_order if desired[k].unique_name}
        if wanted_names:
            from .sapien_live_scripts import CompiledMemory
            memory = CompiledMemory(self.session)
            memory.load_strings()
            owned = set(self.name_slots.values())
            for i,node in enumerate(nodes['object names']):
                if i not in owned and memory.text(struct.unpack_from('<I',node.raw)[0]).casefold() in wanted_names:
                    raise PendingEdit('A live light volume or another placement already uses this scenario name.')
        slots, name_slots, folders = self.slots.copy(), self.name_slots.copy(), self.folders.copy()
        # Forge references may point forward across categories. Reserve every
        # named placement before translating either kind of parent reference.
        for k in create_order:
            if desired[k].unique_name and k not in name_slots:
                if len(nodes['object names']) >= 2048:
                    raise PendingEdit('Live object name slots are full; save and reload')
                name_slots[k] = len(nodes['object names'])
                nodes['object names'].append(tree.Node(self.definitions['object names'], bytearray(8)))
        staged_rows = {}
        for name in {desired[k].block for k in create_order}:
            for row in block(doc.tag.root(), name):
                identity = tags.object_identifier(row)
                if identity is not None: staged_rows[identity.encode()] = row
        touched = set()
        if device_plan.changed:
            nodes['device groups'] = device_plan.nodes
            touched.add('device groups')
        # Folder indices are stable too; new parent folders precede children.
        for i, row in enumerate(block(doc.tag.root(), 'editor folders')):
            path = editor_folder_name(doc, i)
            if path in folders: continue
            node = tree.from_tag(self.layout, row, self.definitions['editor folders'])
            for field, at, _, _ in self.layout.fields(node.definition):
                if field == 'parent folder': struct.pack_into('<i', node.raw, at, folders.get(path.rpartition('/')[0], -1))
            folders[path] = len(nodes['editor folders']); nodes['editor folders'].append(node); touched.add('editor folders')
        folder_rows = {}
        for identity in folder_keys:
            name, index = slots[identity]
            point = desired[identity]
            folder_rows.setdefault(name, {})[index] = point.identifier, folders.get(point.editor_folder, -1)
        folder_fields = {}
        for name in folder_rows:
            at = next((at for path, at, size, _ in tree.fields(self.layout, self.definitions[name])
                       if path == ('object data', 'editor folder') and size == 2), None)
            if at is None:
                raise PendingEdit(f'{name.capitalize()} placements have no live editor folder field.')
            folder_fields[name] = at
        for k in create_order + [k for k in delete_order if k not in desired]:
            point = desired.get(k)
            if point is None:
                name, index = slots[k]
                struct.pack_into('<hh', nodes[name][index].raw, 0, -1, -1)
            else:
                name = point.block
                if k in slots:
                    old_name, index = slots[k]
                    if name != old_name: raise PendingEdit('Reset the scenario ID before changing an object category')
                    node = deepcopy(nodes[name][index])
                else:
                    index = len(nodes[name]); slots[k] = name, index
                    if index >= block_definition('reach', name)['max_count']:
                        raise PendingEdit(f'Live {name} slots are full; save and reload to compact deleted placements')
                    node = tree.from_tag(self.layout, staged_rows[k], self.definitions[name])
                    node.raw[60:68] = point.identifier.pack()
                    nodes[name].append(node)
                authored = tree.from_tag(self.layout, staged_rows[k], node.definition)
                pose_path = ('object data', 'node orientations')
                if pose_path in authored.children and (k not in self.model
                        or self.model[k].node_orientations != point.node_orientations):
                    node.children[pose_path] = authored.children[pose_path]
                allowed = {f.path for f in tags.object_fields('reach', name)}
                allowed |= {('type',), ('name',)}
                allowed |= {('object data', f) for f in ('position', 'rotation', 'scale', 'transform flags', 'editor folder')}
                allowed.add((*attachments.PARENT, 'parent object'))
                for path, at, size, spec in tree.fields(self.layout, node.definition):
                    if path not in allowed: continue
                    if spec['type'] == 'string_id': node.strings[at] = tree.tag_field(staged_rows[k], path).value or ''
                    else: node.raw[at:at+size] = authored.raw[at:at+size]
                struct.pack_into('<h', node.raw, 0, palette_indices[name][key(point.definition)])
                struct.pack_into('<h', node.raw, 2, name_slots[k] if point.unique_name else -1)
                for path, at, size, _ in tree.fields(self.layout, node.definition):
                    if path == ('object data', 'editor folder'): struct.pack_into('<h', node.raw, at, folders.get(point.editor_folder, -1))
                    if path == (*attachments.PARENT, 'parent object'):
                        parent = next((key for key, p in desired.items() if p.unique_name and p.name == point.parent_name), None)
                        struct.pack_into('<h', node.raw, at, name_slots[parent] if parent is not None else -1)
                    if path == forge.PATH:
                        ref = point.map_variant_parent
                        if not ref:
                            struct.pack_into('<h', node.raw, at, -1)
                        elif ref in desired and desired[ref].unique_name and ref in name_slots:
                            struct.pack_into('<h', node.raw, at, name_slots[ref])
                        elif k not in self.model or self.model[k].map_variant_parent != ref:
                            raise PendingEdit(f'{point.name}: the Map Variant Parent is outside the live placement set. Save Scenario Tag and reload.')
                    if any(f.path == path and f.index_block == 'device groups' for f in tags.object_fields('reach', name)):
                        struct.pack_into('<h', node.raw, at, point.options.get(path, -1))
                    if path[-1] == 'runtimeObjectHandle': node.raw[at:at+size] = b'\xff'*size
                nodes[name][index] = node
            touched.add(name)
            if k in name_slots:
                node = nodes['object names'][name_slots[k]]
                node.strings[0] = point.name if point and point.unique_name else ''
                struct.pack_into('<hh', node.raw, 4, point.identifier.type if point and point.unique_name else -1,
                                 index if point and point.unique_name else -1)
                touched.add('object names')
        # Capture current native hidden state, keeping unaffected instances.
        guards, jobs, requests = [*device_plan.guards, *trigger_guards, *scenery_guards, *frame_guards], [], []
        if 'object names' in touched:
            guards.extend(name_guards)
        p = self.process
        folder_writes, folder_cache = [], []
        if folder_rows:
            current_folders, folder_guards = self.read_block('editor folders')
            if [node.raw for node in current_folders] != [node.raw for node in self.nodes['editor folders']]:
                raise PendingEdit('Sapien editor folders changed outside Blender. Reload Live View.')
            guards.extend(folder_guards)
        for name, updates in folder_rows.items():
            if name in touched:
                continue
            offset, stride = self.offsets[name]
            pointer, count, block_guards = self.block_data(self.root + offset, stride, 32768)
            if count != len(self.nodes[name]):
                raise PendingEdit(f'Sapien {name} placements changed outside Blender. Reload Live View.')
            guards.extend(block_guards)
            raw = p.read(pointer, count * stride)
            field = folder_fields[name]
            for index, (identity, folder) in sorted(updates.items()):
                row = index * stride
                loaded = checked_placement_id(raw[row+60:row+68], identity, name, index)
                guards.append((pointer + row + 60, loaded))
                at = row + field
                before, after = raw[at:at+2], struct.pack('<h', folder)
                if before != after:
                    folder_writes.append((pointer + at, before, after))
                folder_cache.append((name, index, field, after, identity.key, pointer + at))
        ordered = sorted(touched)
        for name in ordered:
            if name == 'editor folders' and folder_rows:
                current = current_folders
            else:
                current, more = self.read_block(name)
                guards.extend(more)
            if name not in ('object names', 'editor folders', 'device groups'):
                affected = {slots[k][1] for k in changed if slots[k][0] == name}
                folder_updates = folder_rows.get(name, {})
                for i, node in enumerate(current):
                    if i not in affected:
                        if i in folder_updates:
                            identity, folder = folder_updates[i]
                            checked_placement_id(node.raw[60:68], identity, name, i)
                            struct.pack_into('<h', node.raw, folder_fields[name], folder)
                        nodes[name][i] = node
            offset, stride = self.offsets[name]
            at = self.root+offset; old = p.read(at, 12)
            jobs.append((name, at, old))
            requests.append((len(nodes[name]), stride, old[8:], block_definition('reach', name)['max_count']))
        if len(dict(guards))+len(jobs)+len(folder_writes)+len(trigger_writes)+len(scenery_writes)+sum(len(self.palettes[desired[k].block][1].get(key(desired[k].definition), (0, 0, ()))[2])
                                         for k in changed if k in desired) > native.MAX_ROWS:
            raise PendingEdit('Too many placement guards for a live transaction; save and reload this edit')
        with ExitStack() as cleanup:
            palette_stage = self.palette_loader.stage(pending_palettes, deadline)
            cleanup.callback(palette_stage.close, deadline)
            guards.extend(palette_stage.guards)
            if len(dict(guards))+len(jobs)+len(folder_writes)+len(trigger_writes)+len(scenery_writes)+len(palette_stage.writes)+sum(len(self.palettes[desired[k].block][1].get(key(desired[k].definition), (0, 0, ()))[2])
                    for k in changed if k in desired) > native.MAX_ROWS:
                raise PendingEdit('Too many palette guards for a live transaction; save and reload this edit')
            arena = None
            staged = ()
            if jobs:
                arena = Arena(self, capacity=len(jobs))
                cleanup.callback(arena.close, deadline)
                staged = arena.allocate_many(requests, deadline)
                self.staging.fill([(item.slot, nodes[name]) for item, (name, _, _) in zip(staged, jobs)], deadline)
                guards.extend(arena.guards)
            writes = [*palette_stage.writes, *folder_writes, *trigger_writes, *scenery_writes]
            staged_by_name = {}
            for item, (name, at, old) in zip(staged, jobs):
                writes.append((at, old, item.header))
                staged_by_name[name] = item
            lifecycle = []
            for k, flags in [(k, 1) for k in delete_order] + [(k, 2) for k in create_order]:
                point = desired.get(k, self.model.get(k)); name, index = slots[k]
                palette, available = self.palettes[name]
                if k in desired and key(point.definition) in available: guards.extend(available[key(point.definition)][2])
                lifecycle.append((bytes(nodes[name][index].raw[60:68]), index, flags,
                                  staged_by_name[name].address + index*self.offsets[name][1],
                                  self.root+self.offsets[palette][0]))
            results = native.exchange(self.session, self.expected, guards, writes, deadline,
                                      placements=lifecycle, devices=device_plan.runtime, refresh_triggers=bool(trigger_writes))
            try:
                for item, (_, _, old) in zip(staged, jobs):
                    arena.published(item, old)
                palette_stage.committed()
            except Exception:
                p.sapien_sync_uncertain = True
                raise
        try:
            self.check()
            if trigger_writes:
                triggers.capture()
            device_plan.committed()
            self.slots, self.name_slots, self.folders = slots, name_slots, folders
            for name in touched: self.nodes[name], _ = self.read_block(name)
            for name, index, field, data, identity, address in folder_cache:
                self.nodes[name][index].raw[field:field+2] = data
                if not changed and (pose := self.poses.rows.get(identity)) is not None:
                    # The pose channel's validation can cover the folder
                    # bytes. Refresh that part of its snapshot in place.
                    pose['guards'] = [
                        (at, raw[:address-at] + data + raw[address-at+len(data):])
                        if at <= address and address + len(data) <= at + len(raw) else (at, raw)
                        for at, raw in pose['guards']
                    ]
            self.model = desired
            if changed:
                self.rebind_poses()
            self.move(desired, deadline, physics_moves=physics_moves, edited_ids=edited_ids)
        except Exception:
            p.sapien_sync_uncertain = True
            raise
        self.accepted = edit
        missing = sum(bool(flags & 2) and after == 0xffffffff for (_, _, flags, _, _), (_, after) in zip(lifecycle, results or ()))
        return f'{missing} placement(s) staged without an active engine object' if missing else ''

    def rebind_poses(self):
        self.poses.rows.clear()
        blocks = {}
        for k, point in self.model.items():
            if point.parent_name or point.identifier.key in self.poses.compiled_poses:
                continue
            name, index = self.slots[k]
            if name not in blocks:
                blocks[name] = self.block(self.root+self.offsets[name][0], self.offsets[name][1], 32768)
            addresses, guards = blocks[name]
            at = addresses[index]; raw = self.process.read(at, 88)
            _, available = self.palettes[name]
            if key(point.definition) not in available: continue
            _, tag, more = available[key(point.definition)]
            live_id = checked_placement_id(raw[60:68], point.identifier, name, index)
            self.poses.rows[point.identifier.key] = dict(address=at, pose=raw[8:36], tag=tag, definition=point.definition, live_id=live_id,
                guards=guards+more+[(at, raw[:4]), (at+60, raw[60:88])])

    def live_id(self, authored_id):
        name, index = self.slots[authored_id]
        return self.nodes[name][index].raw[60:68]

    def move(self, desired, deadline, *, physics_moves=None, edited_ids=()):
        for point in desired.values():
            row = self.poses.rows.get(point.identifier.key)
            if row is None: continue
            if same_pose_bytes(struct.pack('<7f', *point.position, *point.rotation, point.scale), row['pose']): continue
            transform = Transform(point.name, point.definition, point.position, point.rotation, point.scale, True,
                                  identifier=point.identifier, source_scenario=self.document.path)
            wake = physics_moves if point.identifier.key in edited_ids else None
            try: self.poses.apply(transform, deadline, physics_moves=wake)
            except ValueError as exc:
                if 'no active object' not in str(exc): raise

