"""Guarded live designer definitions; resource/object refresh is explicit."""
from copy import copy, deepcopy
from dataclasses import dataclass
from pathlib import Path
import struct
from typing import Callable

from .sapien_authoring import Memory
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_script_point_sets import Staging
from .sapien_mission import references
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from ..tags import scenario_designer_zones as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument

DEFINITION = 'scenario_designer_zone_block'


@dataclass(frozen=True)
class DesignerPublication:
    guards: list
    writes: list
    refresh: bool
    retiring: int
    committed: Callable[[bool], None]


class DesignerZones(Memory):
    def __init__(self, session, root, source, placements, deadline):
        super().__init__(session);native.require_ready(self.process)
        self.root_path, self.source, self.placements = Path(root), source, placements
        self.layout = Layout();self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        # The placement writer already captured this loaded scenario. Reuse its
        # read-only document rather than retaining another complete tag copy.
        self.document = placements.document
        self.current = tags.catalog(self.document);self.accepted = None
        self.capture(deadline);self.query(deadline)

    def query(self, deadline):
        self.active_mask = self.staging.operations([(20, 0, 0, 0, 0)], deadline)[0]

    def available(self, doc):
        result = tags.palettes(doc)
        for kind, category in (*tags.KINDS.items(), ('character', 'characters')):
            result[kind] = tuple(tags.path_key(p) if p else f'#index:{i}' for i, p in enumerate(self.placements.palette_loader.paths[category]))
        return result

    def capture(self, deadline):
        self.staging.intern([r.name for r in self.current.rows if not r.deleted], deadline)
        addresses, self.guards = self.block(self.root+0x740, 188, 32)
        self.nodes = [tree.read(self, at, DEFINITION, self.guards) for at in addresses]
        if len(self.nodes) < len(self.current.rows):raise PendingEdit('Designer-zone definitions changed outside Blender. Reload Live View.')
        available = self.available(self.document)
        for i, row in enumerate(self.current.rows):
            expected = self.staging.strings[row.name] if not row.deleted else 0
            if struct.unpack_from('<I', self.nodes[i].raw)[0] != expected:raise PendingEdit('Designer-zone names changed outside Blender. Reload Live View.')
            members = set()
            for kind in tags.SPECS:
                for child in self.nodes[i].children[(kind,)]:
                    index = struct.unpack_from('<h', child.raw)[0]
                    members.add((kind, available[kind][index] if 0 <= index < len(available[kind]) else f'#index:{index}'))
            if members != (set() if row.deleted else set(row.members)) or struct.unpack_from('<I', self.nodes[i].raw, 4)[0] != row.flags:
                raise PendingEdit('Designer-zone contents changed outside Blender. Reload Live View.')

    def baseline(self, edit):
        # Other editors can save zone masks, palettes and scripts without
        # changing the designer revision. Re-read those shared namespaces on
        # an edit event, never from the per-frame polling path.
        with read_only_tags(), ScenarioDocument(self.root_path/self.source, tags_root=self.root_path, game='reach', must_exist=True) as saved:
            data = saved.tag.write_to_bytes()
        doc = copy(self.document);doc._tag = doc.api.TagFile.read_from_bytes(data)
        tags.validate(edit, tags.catalog(doc, edit.before))
        if self.accepted is None:
            if tags.values(self.current) != tags.values(edit.before):raise PendingEdit('Loaded designer zones differ from Blender. Reload Live View.')
            self.current = edit.before
        return doc

    def apply(self, edit, client, deadline, *, action=None, undo=False, zone_edit=None, publish_zones=None,
              pending_triggers=None):
        self.check();self.query(deadline)
        if self.accepted == edit and not action and not undo:return ''
        try:
            doc = self.baseline(edit)
            if zone_edit:
                from ..tags import scenario_zone_sets
                scenario_zone_sets.stage(doc, zone_edit, allow_unbuilt=True,
                                        designer_names=tuple('' if r.deleted else r.name for r in edit.after.rows),
                                        pending_triggers=pending_triggers)
            available = self.available(doc)
            loader = self.placements.palette_loader
            tags.stage(doc, edit, available=available)
        except (ValueError, KeyError) as exc:raise PendingEdit(str(exc)) from exc
        desired = edit.after
        changed = [i for i, row in enumerate(desired.rows) if i >= len(self.current.rows) or row != self.current.rows[i]]
        removed = list(range(len(desired.rows), len(self.current.rows)))
        content = [i for i in changed if i >= len(self.current.rows) or (desired.rows[i].members, desired.rows[i].deleted) != (self.current.rows[i].members, self.current.rows[i].deleted)] + removed
        membership_changed = any(
            (set(desired.rows[i].members) if i < len(desired.rows) and not desired.rows[i].deleted else set()) !=
            (set(self.current.rows[i].members) if i < len(self.current.rows) and not self.current.rows[i].deleted else set())
            for i in content)
        # Even an inactive zone can take a tag out of the global resource set.
        # All palette-membership changes therefore require an explicit apply.
        if (membership_changed or any(self.active_mask & (1 << i) for i in content)) and action != 'APPLY' and not undo:
            raise PendingEdit('Designer-zone contents are staged. Choose Apply Contents to refresh loaded objects.')
        if content:
            # Shipped scenarios contain unresolved entries in unrelated,
            # inactive zones. Validate newly assigned dependencies only.
            requested = [path for i in content if i < len(desired.rows) and not desired.rows[i].deleted
                         for kind, path in set(desired.rows[i].members)-(set(self.current.rows[i].members) if i < len(self.current.rows) else set())
                         if not path.startswith('#index:')]
            loader.dependencies.validate(requested, deadline, lambda p: tags.path_key(p) in loader.loaded or
                                         any(tags.path_key(p) in rows[1] for rows in loader.available.values()))
        self.capture(deadline)
        activated = False
        if changed or removed:
            mapping = {i: None if i >= len(desired.rows) or desired.rows[i].deleted else i for i, r in enumerate(self.current.rows) if not r.deleted}
            retired = sum(1 << i for i, target in mapping.items() if target is None)
            if retired and publish_zones is not None:
                if any((row.required | row.forbidden) & retired for row in zone_edit.after.sets):
                    raise PendingEdit('A zone set still uses a retired designer zone. Clear that membership before deleting it.')
            elif retired:
                zone_addresses, _ = self.block(self.root+0xac, 316, 48)
                zw = getattr(self.session, 'sapien_authoring_state', {}).get('zone_sets')
                live_zones = {r.uid for r in zw.current.sets} if zw else None
                relevant = [at for i, at in enumerate(zone_addresses) if zw is None or zw.slots[i] in live_zones]
                if any((a | b) & retired for at in relevant for a, b in [struct.unpack('<II', self.process.read(at+0x11c, 8))]):
                    raise PendingEdit('Apply the zone-set membership changes before deleting a referenced designer zone.')
            more, writes = references(self, (), (), mapping={'DESIGNER': mapping}, types={'DESIGNER': tags.TYPE}, labels={'DESIGNER': 'designer_zone'})
            guards = self.guards+more
            rows = list(tags.block(doc.tag.root(), tags.BLOCK))
            nodes = [tree.from_tag(self.layout, row, DEFINITION) for row in rows]
            while len(nodes) < len(self.nodes):
                node = deepcopy(self.nodes[len(nodes)]);node.strings[0] = ''
                for path in node.children:node.children[path] = []
                nodes.append(node)
            header = self.root + 0x740
            old = self.process.read(header, 12)
            arena = Arena(self, capacity=1)
            try:
                detached = arena.allocate(len(nodes), 188, old[8:], deadline, limit=32)
                self.staging.fill([(detached.slot, nodes)], deadline)

                def committed(zone_activated):
                    nonlocal activated
                    arena.published(detached, old)
                    self.current = desired
                    activated = zone_activated

                publication = DesignerPublication([*guards, *arena.guards],
                                                  [*writes, (header, old, detached.header)],
                                                  bool(content), retired, committed)
                if publish_zones is None:
                    native.exchange(self.session, self.expected, publication.guards, publication.writes,
                                    deadline, refresh_designers=publication.refresh)
                    committed(False)
                else:
                    publish_zones(publication)
            finally:
                arena.close(deadline)
            self.placements.palette_loader.refresh()
        if action == 'APPLY' or undo and content:
            # A joint activation has already reconciled the intended mask.
            # A second designer sync would reload the editor's previous mask.
            if not activated:
                import time
                client.request('(designer_zone_sync)', max(.001, deadline-time.monotonic()))
            self.placements.rebind_poses()
        self.query(deadline);self.capture(deadline);self.accepted = edit
        return 'Designer-zone definitions updated in Sapien.'
