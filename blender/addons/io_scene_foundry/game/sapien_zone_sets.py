"""Guarded streaming-definition edits with explicit native zone activation.

Live slots retain their indices until reload. Deletion retires a slot instead
of retargeting running scripts or the engine's current/prepared zone indices.
"""
from copy import copy, deepcopy
from dataclasses import replace
from pathlib import Path
import struct
import time

from .sapien_authoring import Memory, root_layout
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_edit_status import RebuildRequired, ReloadRequired
from .sapien_script_point_sets import Staging
from .sapien_mission import references
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from ..tags import scenario_zone_sets as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_ai import block, value

DEFINITION = 'scenario_zone_set_block'
CURRENT = 0x217ebc0
ACTIVE_BSPS = 0x466d530
AUTHORED = ('flags', *tags.FIELDS.values(), 'hint previous zone set')
PREVIOUS_SLOT = 'foundry:previous-active-zone'


class ZoneSets(Memory):
    def __init__(self, session, root, source, deadline, triggers=None, *, sky_slots=None):
        super().__init__(session);native.require_ready(self.process)
        self.root_path, self.source, self.layout = Path(root), source, Layout()
        self.staging = object.__new__(Staging);self.staging.owner = self;self.staging.strings = {'': 0}
        with read_only_tags():self.document = ScenarioDocument(self.root_path/source, tags_root=root, game='reach', must_exist=True)
        self.current = tags.catalog(self.document);self.baselines = {self.current.revision: self.current}
        self.documents = {self.current.revision: self.document.tag.write_to_bytes()}
        self.slots = [r.uid for r in self.current.sets];self.accepted = None;self.generated = {}
        self.sky_slots, self.generated_sky_slots = sky_slots, {}
        self.audibility_preview = False
        self.activation_history=[]
        self.triggers = triggers
        if triggers:triggers.zone_sets = self
        self.capture(deadline, loaded=True)
        self.query()

    def query(self):
        self.check();self.active = struct.unpack('<i', self.process.read(self.process.base+CURRENT, 4))[0]
        self.active_uid = self.slots[self.active] if 0 <= self.active < len(self.slots) else ''
        # 466d530 includes prepared resources. The game-global accessor returns
        # only the BSPs participating in the current simulation/rendering set.
        self.loaded_mask = struct.unpack('<I', self.process.read(self.process.base+ACTIVE_BSPS, 4))[0]
        self.active_mask, self.active_designers = self.staging.operations([(19, 0, 0, 0, 0), (20, 0, 0, 0, 0)], time.monotonic()+10)
        self.designer_restrictions = bool(self.process.read(self.process.base+0x466d549, 1)[0])

    def capture(self, deadline, *, loaded=False):
        self.staging.intern([r.name for r in self.current.sets], deadline)
        addresses, self.guards = self.block(self.root+0xac, 316, 48)
        if len(addresses) != len(self.slots):raise PendingEdit('Sapien zone sets changed outside Blender. Reload Live View.')
        self.nodes = [tree.read(self, a, DEFINITION, self.guards) for a in addresses]
        restore = []
        for row in self.current.sets:
            node = self.nodes[self.slots.index(row.uid)];raw = node.raw
            forbidden = struct.unpack_from('<I', raw, 0x120)[0]
            # Tag loading regenerates the hidden forbidden mask as the
            # complement of required zones (including retired empty slots).
            # Recognize this one verified postprocess result on initial bind
            # and restore Blender's authored mask without switching resources.
            derived = ((1 << len(self.current.designers))-1) & ~row.required
            if loaded and forbidden != row.forbidden and forbidden == derived:
                restore.append((node.address+0x120, bytes(raw[0x120:0x124]), struct.pack('<I', row.forbidden)))
                raw = bytearray(raw);struct.pack_into('<I', raw, 0x120, row.forbidden)
            if (struct.unpack_from('<I', raw)[0] != self.staging.strings[row.name]
                    or any(struct.unpack_from('<I', raw, at)[0] != getattr(row, field)
                           for field, at in (('bsps', 0x10c), ('designs', 0x110), ('required', 0x11c), ('forbidden', 0x120), ('cinematics', 0x124), ('flags', 0x108)))):
                raise PendingEdit('Loaded zone-set definitions differ from Blender. Reload Live View to restore Blender authority.')
        if restore:
            native.exchange(self.session, self.expected, list(dict(self.guards).items()), restore, deadline)
            self.capture(deadline)

    def baseline(self, edit, designer_names=None):
        if edit.before.revision not in self.baselines:
            with read_only_tags(), ScenarioDocument(self.root_path/self.source, tags_root=self.root_path, game='reach', must_exist=True) as doc:
                cat = tags.catalog(doc, edit.before);data = doc.tag.write_to_bytes()
            if cat.revision != edit.before.revision or tags.values(cat) != tags.values(self.current):
                raise PendingEdit('Zone sets changed outside Blender. Reload Live View and their workspace.')
            self.baselines[cat.revision], self.documents[cat.revision] = cat, data
        base = self.baselines[edit.before.revision];tags.validate(edit, base, designer_names=designer_names)
        if self.accepted is None:
            if tags.values(self.current) != tags.values(edit.before):raise PendingEdit('Zone-set baseline differs from the loaded scenario.')
            ids = {a.uid: b.uid for a, b in zip(self.current.sets, edit.before.sets)}
            self.slots = [ids.get(k, k) for k in self.slots];self.current = edit.before
        return base

    def patch_trigger_document(self, doc, ids, *, catalog=None):
        """Let the trigger writer validate names against the authored namespace."""
        rows = block(doc.tag.root(), 'zone sets');rows.clear()
        for entry in (catalog or self.current).sets:rows[rows.add()].field('name').set(entry.name)
        if self.triggers:
            names = dict(zip(self.triggers.live_ids, self.triggers.names))
            for uid, row in zip(ids, block(doc.tag.root(), 'trigger volumes')):
                if uid in names:row.field('name').set(names[uid])

    def visibility(self):
        self.query()
        if not 0 <= self.active < len(self.nodes):return
        guards = [];address = self.block(self.root+0xac, 316, 48)[0][self.active]
        zone = tree.read(self, address, DEFINITION, guards)
        mask = struct.unpack_from('<I', zone.raw, 0x10c)[0]
        index = struct.unpack_from('<i', zone.raw, 0x104)[0]
        rows, _ = self.block(self.root+0x94, 44, 49)
        if not 0 <= index < len(rows):
            raise RebuildRequired('Activate the set to finish building its visibility data before saving.')
        pvs = tree.read(self, rows[index], 'scenario_zone_set_pvs_block', guards)
        if struct.unpack_from('<Ih', pvs.raw) != (mask, 11):
            raise RebuildRequired('The active zone-set visibility data is not ready.')
        index = struct.unpack_from('<i', zone.raw, 0x12c)[0]
        rows, _ = self.block(self.root+0xa0, 100, 49)
        audio = tree.read(self, rows[index], 'game_audibility_block', guards) if 0 <= index < len(rows) else None
        self.generated[mask] = (mask, pvs, zone.children[('planar fog visibility',)], audio)
        if self.sky_slots is not None:
            self.generated_sky_slots[mask] = self.sky_slots()

    def visibility_for_save(self, edit, target_slots, initial_slots):
        from ..tags.scenario_zone_visibility import with_sky_slots

        old = {row.uid: row.bsps for row in edit.before.sets}
        needed = {row.bsps for row in edit.after.sets if row.bsps != old.get(row.uid, old.get(row.template))}
        result = {}
        for mask in needed.intersection(self.generated):
            sources = self.generated_sky_slots.get(mask)
            result[mask] = with_sky_slots(self.generated[mask], initial_slots if sources is None else sources,
                                          target_slots)
        return result

    def preview_audibility(self, client, deadline):
        self.check();self.query()
        if not self.active_uid or not self.active_mask:
            raise PendingEdit('Activate a zone set with structure BSPs first.')
        index, mask = self.active, self.active_mask
        enabled = client.request('(set enable_audibility_generation true)', max(.001, deadline-time.monotonic()))
        if not enabled.value:
            raise PendingEdit('Sapien did not enable audibility generation.')
        status, = self.staging.operations([(native.REFRESH_ACTIVE_ZONE, index, 0, 0, 0)], deadline)
        self.visibility()
        if not status or self.active != index or self.active_mask != mask or self.generated[mask][3] is None:
            raise PendingEdit('Sapien could not prepare audibility for the loaded zone set.')
        self.audibility_preview = True
        return 'Audibility preview enabled for the loaded zone set.'

    def restore_activation_mask(self, index, authored, excluded, deadline):
        try:
            addresses, guards = self.block(self.root + 0xac, 316, 48)
            native.exchange(self.session, self.expected, guards,
                            [(addresses[index] + 0x120, struct.pack('<I', authored | excluded),
                              struct.pack('<I', authored))], deadline)
        except Exception:
            self.process.sapien_sync_uncertain = True
            raise

    def apply(self, edit, deadline, *, action=None, client=None, undo=False, designer_names=None, designer_update=None,
              trigger_edit=None, placements=None):
        self.check();self.query()
        if action and action[0] == 'AUDIBILITY':
            if designer_update is not None or trigger_edit is not None:
                raise PendingEdit('Apply the zone-set membership before previewing audibility.')
            return self.preview_audibility(client, deadline)
        try:
            base = self.baseline(edit, designer_names)
            doc = copy(self.document);doc._tag = doc.api.TagFile.read_from_bytes(self.documents[base.revision])
            pending = trigger_edit.pending_changes() if trigger_edit is not None else None
            desired = tags.stage(doc, edit, allow_unbuilt=True, designer_names=designer_names,
                                 pending_triggers=pending).catalog
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        if designer_update is not None and desired.sets == self.current.sets:
            raise PendingEdit('The joint designer-zone update needs its replacement membership.')
        self.query()
        old_by_id, desired_by_id = ({r.uid: r for r in c.sets} for c in (self.current, desired))
        if any(row.cinematics != old_by_id[uid].cinematics for uid, row in desired_by_id.items() if uid in old_by_id):
            raise PendingEdit('Close Sapien Live View before editing cinematic zone membership.')
        activating = action and action[0] == 'ACTIVATE'
        target = action[1] if activating else None
        active_before=self.active_uid
        replacing_active = False
        if action and action[0] in {'PREPARE', 'ACTIVATE'}:
            entry = desired_by_id.get(action[1])
            if entry is None:raise PendingEdit('The selected zone set was removed. Select another set.')
            for mask, block_name, field in ((entry.bsps, 'structure bsps', 'structure bsp'), (entry.designs, 'structure designs', 'structure design')):
                for i, row in enumerate(block(doc.tag.root(), block_name)):
                    if not mask & (1 << i):continue
                    ref = doc.reference(row, field)
                    if ref is None or not (self.root_path/ref.RelativePathWithExtension).is_file():
                        raise PendingEdit(f'{entry.name}: a required {field} tag is missing. Restore it before activation.')
        if self.active_uid in old_by_id:
            if undo and self.active_uid not in desired_by_id and not activating:
                target=next((uid for uid in reversed(getattr(self,'activation_history',())) if uid in desired_by_id),None)
                activating=target is not None
            if self.active_uid not in desired_by_id and not (activating and target in desired_by_id):
                raise PendingEdit('Activate another zone set before deleting the loaded set.')
            old, new = old_by_id[self.active_uid], desired_by_id.get(self.active_uid)
            if new and any(getattr(old, k) != getattr(new, k) for k in tags.FIELDS):
                if undo:activating, target = True, self.active_uid
                elif not activating:raise PendingEdit('Loaded-set membership is staged. Choose Activate to apply it without an unexpected unload.')
                replacing_active = True
        retiring = designer_update.retiring if designer_update is not None else 0
        if self.active_designers & retiring and not activating:
            raise PendingEdit('Choose Activate to unload the retiring designer zones with their replacement.')
        excluded = 0
        if activating:
            row = desired_by_id[target]
            names = designer_names if designer_names is not None else desired.designers
            # Reach can register unnamed native slots on a fresh load too.
            # Preserve authored masks that already explicitly use such slots.
            unnamed = sum(1 << i for i, name in enumerate(names) if not name)
            excluded = (retiring | unnamed) & ~(row.required | row.forbidden)
        if self.accepted == edit and not action and not undo and designer_update is None:return ''
        self.capture(deadline)
        if desired.sets != self.current.sets:
            desired_slots = self.slots + [r.uid for r in desired.sets if r.uid not in self.slots]
            if replacing_active and PREVIOUS_SLOT not in desired_slots:desired_slots.append(PREVIOUS_SLOT)
            if len(desired_slots) > 48:
                raise ReloadRequired('All 48 live zone slots are in use. Undo this edit, then save and reload to reclaim retired slots.')
            mapping = {i: i if uid in desired_by_id else None for i, uid in enumerate(self.slots) if uid in old_by_id}
            more, writes = references(self, (), (), mapping={'ZONE': mapping}, types={'ZONE': tags.TYPE}, labels={'ZONE': 'zone_set'})
            guards = self.guards+more+[(self.process.base+CURRENT, struct.pack('<i', self.active))]
            source_rows = dict(zip((r.uid for r in desired.sets), block(doc.tag.root(), 'zone sets')))
            nodes = []
            pvs_rows, pg = self.block(self.root+0x94, 44, 49);guards.extend(pg)
            pvs = {struct.unpack('<I', self.process.read(at, 4))[0]: i for i, at in enumerate(pvs_rows)}
            for i, uid in enumerate(desired_slots):
                row = desired_by_id.get(uid)
                if row is None:
                    # Native teardown maps old clusters using the old zone's
                    # complete BSP mask, not just its PVS index. During the
                    # guarded switch, point the current-index accessor at an
                    # unchanged shadow, then activate the edited original slot.
                    node = deepcopy(self.nodes[self.active] if uid == PREVIOUS_SLOT and replacing_active else self.nodes[i])
                    node.strings[0] = f'foundry_retired_zone_{i}'
                    struct.pack_into('<i', node.raw, 0x128, -1);nodes.append(node);continue
                origin = uid if uid in self.slots else row.template
                node = deepcopy(self.nodes[self.slots.index(origin)]) if origin in self.slots else tree.from_tag(self.layout, source_rows[uid], DEFINITION)
                tree.set_fields(self.layout, node, source_rows[uid], ('name', 'name string', *AUTHORED, 'runtime bsp zone flags', 'sruntime tructure design zone flags'))
                if uid == target and excluded:
                    # Removing a required bit alone leaves an already-loaded
                    # optional zone in Reach's active mask. During the switch
                    # explicitly forbid retiring slots so their state unloads.
                    struct.pack_into('<I', node.raw, 0x120, row.forbidden | excluded)
                struct.pack_into('<i', node.raw, 0x128, desired_slots.index(row.previous) if row.previous else -1)
                prior = old_by_id.get(origin)
                if prior is None or prior.bsps != row.bsps:
                    struct.pack_into('<i', node.raw, 0x104, pvs.get(row.bsps, -1))
                    matching = next((r for r in self.current.sets if r.bsps == row.bsps), None)
                    if matching:
                        other = self.nodes[self.slots.index(matching.uid)]
                        node.raw[0x12c:0x130] = other.raw[0x12c:0x130]
                        node.children[('planar fog visibility',)] = deepcopy(other.children[('planar fog visibility',)])
                    else:
                        struct.pack_into('<i', node.raw, 0x12c, -1);node.children[('planar fog visibility',)] = []
                nodes.append(node)
            if replacing_active:
                writes.append((self.process.base+CURRENT, struct.pack('<i', self.active), struct.pack('<i', desired_slots.index(PREVIOUS_SLOT))))
            # Renamed transition names and their compiled string-ID references
            # were checked by the tag planner. Existing trigger geometry stays.
            renamed_triggers = []
            changes = tags.renames(self.current, desired)
            retired = frozenset(name for name, destination in changes.items() if destination is None)
            if self.triggers and changes:
                self.triggers.capture()
                for i, name in enumerate(self.triggers.names):
                    b = tags.triggers.parse(name)
                    if b.kind not in ('PREPARE', 'COMMIT') or b.zone.casefold() not in changes:continue
                    new = changes[b.zone.casefold()]
                    if new is None:
                        if trigger_edit is None:
                            raise PendingEdit(f'Trigger {name} still uses the removed zone set.')
                        continue
                    prefix = name[:name.index(':')+1];name = prefix+new+(':'+b.suffix if ':' in name[len(prefix):] else '')
                    renamed_triggers.append((i, name))
                if trigger_edit is None:
                    self.triggers.staging.intern([n for _, n in renamed_triggers], deadline)
                    for i, name in renamed_triggers:
                        n = self.triggers.nodes[i];guards.append((n.address, bytes(n.raw[:4])))
                        writes.append((n.address, bytes(n.raw[:4]), struct.pack('<I', self.triggers.staging.strings[name])))
            header = self.root + 0xac
            old = self.process.read(header, 12)
            arena = Arena(self, capacity=1)
            try:
                detached = arena.allocate(len(nodes), 316, old[8:], deadline, limit=48)
                self.staging.fill([(detached.slot, nodes)], deadline)
                if designer_update is not None:
                    guards.extend(designer_update.guards)
                    writes.extend(designer_update.writes)
                guards.extend(arena.guards)
                writes.append((header, old, detached.header))
                refresh_designers = designer_update is not None and designer_update.refresh
                active_target = desired_slots.index(target) if activating else None

                def committed():
                    arena.published(detached, old)
                    if designer_update is not None:
                        designer_update.committed(bool(activating))
                    self.slots, self.current = desired_slots, desired

                if trigger_edit is not None:
                    from .sapien_triggers import ZonePublication
                    renamed = {self.triggers.live_ids[i]: name for i, name in renamed_triggers}
                    publication = ZonePublication(desired, renamed, retired, guards, writes, refresh_designers, active_target, committed)
                    self.triggers.apply(trigger_edit, deadline, placements=placements, zone_update=publication)
                else:
                    native.exchange(self.session, self.expected, guards, writes, deadline, refresh_triggers=True,
                                    refresh_designers=refresh_designers, activate_zone=active_target)
                    committed()
                if excluded:
                    self.restore_activation_mask(self.slots.index(target), desired_by_id[target].forbidden, excluded, deadline)
                if self.triggers and trigger_edit is None:
                    for i, name in renamed_triggers:self.triggers.names[i] = name
                    self.triggers.capture();self.triggers.accepted = None
            finally:
                arena.close(deadline)
        elif activating:
            index = self.slots.index(target)
            if excluded:
                row = desired_by_id[target]
                mask_at = self.nodes[index].address + 0x120
                native.exchange(self.session, self.expected, self.guards,
                                [(mask_at, struct.pack('<I', row.forbidden), struct.pack('<I', row.forbidden | excluded))],
                                deadline, activate_zone=index)
                self.restore_activation_mask(index, row.forbidden, excluded, deadline)
            else:
                self.staging.operations([(18, index, 0, 0, 0)], deadline)
        if action and action[0] == 'PREPARE':
            name = desired_by_id[action[1]].name
            client.request(f'(prepare_to_switch_to_zone_set "{name}")', max(.001, deadline-time.monotonic()))
        self.query();self.capture(deadline)
        if activating:
            if self.active_uid != target or self.active_mask != desired_by_id[target].bsps:
                raise PendingEdit('Sapien could not fully activate the selected BSP membership. Reload Live View before continuing.')
            row = desired_by_id[target]
            if row.required & ~self.active_designers or (row.forbidden | excluded) & self.active_designers:
                raise PendingEdit('Sapien has not finished applying designer-zone membership. Refresh the loaded state before saving.')
            self.visibility()
            if active_before!=target:self.activation_history.append(active_before)
        self.accepted = edit
        return 'Zone-set definitions updated in Sapien.'
