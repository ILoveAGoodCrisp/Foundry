"""Reach jump/climb geometry and navigation connections, committed together."""
from contextlib import ExitStack
from copy import copy
from pathlib import Path
import struct

from .sapien_authoring import Memory
from .sapien_edit_status import RebuildRequired
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from .sapien_navigation import floor_sector
from ..tags import scenario_jump_hints as tags, scenario_jump_connections as graph
from ..tags.scenario_ai import block
from ..tags.scenario_floor_points import SurfaceLookup
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


class JumpHints(Memory):
    def __init__(self, session, tags_root, source, objectives):
        super().__init__(session)
        self.layout, self.objectives = Layout(), objectives
        with read_only_tags():
            self.document = ScenarioDocument(Path(tags_root)/source, tags_root=tags_root, game='reach', must_exist=True)
        self.baselines = {tags.catalog(self.document).revision: self.document.tag.write_to_bytes()}
        self.current_catalog = tags.catalog(self.document)
        self.accepted = self.prepared = None
        self.owned_bsps = set()
        self.climb_slots = {}
        self.staging = object.__new__(tree.Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        self.capture()
        groups = block(self.document.tag.root(), tags.HINTS)
        for name, _, size in tags.AUTHORED:
            width = 68 if name == tags.QUADS else size
            expected = [bytes(row.raw[:width]) for row in block(groups[0], name)] if len(groups) else []
            if expected != [row[:width] for row in self.authored.get(name, ())]:
                raise PendingEdit('Loaded Sapien hints differ from the saved tag. Reload Live View before editing.')
        rails = tags.rail_rows(groups[0]) if len(groups) else ()
        if [bytes(row.raw[:2]) for row in rails] != [row[:2] for row in self.rails]:
            raise PendingEdit('Loaded giant rails differ from the saved tag. Reload Live View before editing hints.')

    def flat(self, header, stride, guards):
        addresses, more = self.block(header, stride, 65536)
        guards.extend(more)
        raw = self.process.read(addresses[0], len(addresses)*stride) if addresses else b''
        if addresses:
            guards.extend((addresses[0]+i, raw[i:i+64]) for i in range(0, len(raw), 64))
        return [raw[i:i+stride] for i in range(0, len(raw), stride)]

    def capture(self):
        groups, guards = self.block(self.root+0x404, 132, 1)
        self.group = groups[0] if groups else None
        self.authored = {}
        self.rails = []
        if groups:
            for name, at, size in tags.AUTHORED:
                self.authored[name] = self.flat(groups[0]+at, size, guards)
            # Climb edits can reuse a line slot only while its rail consumers are unchanged.
            giants_at = next(at for name, at, _, _ in self.layout.fields('user_hint_block') if name == tags.GIANTS)
            giants, more = self.block(groups[0]+giants_at, self.layout.schema['structs']['user_hint_giant_block']['size'], 1)
            guards.extend(more)
            if giants:
                rails_at = next(at for name, at, _, _ in self.layout.fields('user_hint_giant_block') if name == tags.RAILS)
                self.rails = self.flat(giants[0]+rails_at, self.layout.schema['structs']['user_hint_giant_rail_block']['size'], guards)
        self.hint_guards = guards
        self.path_headers, self.path_guards = self.block(self.root+0x3f8, 148, 16)
        self.graphs, self.graph_guards = {}, {}
        for bsp, header in enumerate(self.path_headers):
            guards = []
            self.graphs[bsp] = {name: tuple(self.flat(header+at, size, guards)) for name, at, size in
                               (('sectors', 0, 8), ('vertices', 48, 12), ('pathfinding hints', 72, 20))}
            self.graph_guards[bsp] = guards

    def document_for(self, revision):
        if revision not in self.baselines:
            with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root,
                                                   game='reach', must_exist=True) as doc:
                if not tags.matches_revision(doc,revision):
                    raise PendingEdit('Navigation hints changed on disk; reload the hint editor.')
                self.baselines[revision] = doc.tag.write_to_bytes()
        doc = copy(self.document)
        doc._tag = doc.api.TagFile.read_from_bytes(self.baselines[revision])
        return doc

    def clearance(self, points, deadline):
        p = self.process; slot = p.sapien_sync_callback+native.SCRATCH+0x600
        p.write(slot, struct.pack('<12f', *(v for point in points for v in point)))
        return native.exchange(self.session, self.expected, self.path_guards, [], deadline,
            operations=[(14, slot, slot+12, slot+24, slot+36)])[0] & 63

    def generate(self, doc, deadline, affected):
        catalog = tags.catalog(doc)
        if catalog.restriction or set(catalog.unsupported) & {kind for _, kind in affected}:
            raise PendingEdit(catalog.restriction or 'Attached or unresolved navigation hints require a navigation rebuild.')
        data = block(doc.tag.root(), 'ai pathfinding data')
        self.loaded_guards = []
        for bsp in {bsp for bsp, kind in affected}:
            if not 0 <= bsp < len(self.path_headers): raise PendingEdit('Generate navigation for this BSP first.')
            # Sapien's loaded BSP resource cache (57e4a0). An inactive BSP must
            # never be passed to its asserting pathfinding accessor.
            cache = self.process.base+0x47dd7f0+bsp*0x490
            structure, address = self.process.read(cache+8, 8), self.process.read(cache+0x78, 8)
            if not any(structure) or struct.unpack('<Q', address)[0] != self.path_headers[bsp]:
                raise PendingEdit('Load the hint’s BSP in the active zone set before editing its routes.')
            self.loaded_guards.extend(((cache+8, structure), (cache+0x78, address)))
        connections = {key: [] for key in affected}
        unattached = 0
        with read_only_tags(), ExitStack() as stack:
            lookup = SurfaceLookup(doc, stack)
            for hint in catalog.hints.values():
                if not any((bsp, hint.kind) in affected for bsp in hint.bsps): continue
                if hint.bsps[0] != hint.bsps[1]: raise PendingEdit('Cross-BSP hint connections require a navigation rebuild.')
                bsp = hint.bsps[0]
                if bsp >= len(data): raise PendingEdit('Generate navigation for this BSP before adding navigation hints.')
                if hint.kind == 'CLIMB':
                    connection = self.climb(hint, lookup, deadline)
                    if connection: connections[bsp, 'CLIMB'].append(connection)
                    else: unattached += 1
                    continue
                for interval in graph.spans(data[bsp], hint):
                    hits = []
                    for offset in (0, 2):
                        point = graph.lerp(*hint.points[offset:offset+2], sum(interval)/2)
                        hit = floor_sector(self.session, (*point[:2], point[2]+.25), .65, deadline, self.expected)
                        if not lookup.check(hit, bsp): break
                        hits.append(hit)
                    if len(hits) != 2 or hits[0].sector == hits[1].sector: continue
                    points = graph.projected(hint, interval, hits)
                    directions = [(hits[0].sector, hits[1].sector, points)]
                    if hint.bidirectional: directions.append((hits[1].sector, hits[0].sector, points[2:]+points[:2]))
                    for source, target, quad in directions:
                        controls, mask = graph.settings(hint, self.clearance(quad, deadline))
                        if mask: connections[bsp, 'JUMP'].append(graph.Connection(source, target, quad, mask, controls))
        compiled = {}
        self.next_climb_slots = dict(self.climb_slots)
        for bsp, kind in sorted(affected):
            owned = None
            if kind == 'CLIMB':
                owned = self.climb_slots.get(bsp)
                if owned is None: owned = self.climb_ownership(bsp)
            result = graph.build(data[bsp], connections[bsp, kind], kind=5 if kind == 'CLIMB' else 1, owned=owned)
            if kind == 'CLIMB':
                self.next_climb_slots[bsp] = set(owned) | set(range(len(block(data[bsp], 'pathfinding hints')), len(result['pathfinding hints'])))
            # Each hint kind preserves the other's latest graph, including
            # mixed edits and undo across a disk save.
            graph.apply_rows(doc, {bsp: result})
            compiled[bsp] = result
        self.unattached = unattached
        return compiled

    def climb_ownership(self, bsp):
        """Object model markers can also generate hoists. Never remove them.

        Authored world-space lines identify their start and outward direction.
        Ambiguous overlapping model/authored routes must remain untouched.
        After binding, keep exact slot ownership through moves/deletes/undo.
        """
        from collections import Counter
        from math import dist
        rows = self.graphs[bsp]
        groups = Counter(h.points for h in self.current_catalog.hints.values() if h.kind == 'CLIMB' and h.bsps == (bsp, bsp))
        owned = set()
        for points, count in groups.items():
            start, end = points
            width = dist(start[:2], end[:2])
            if width < 1e-6: continue
            outward = ((start[0]-end[0])/width, (start[1]-end[1])/width, 0.)
            matches = []
            for index, raw in enumerate(rows['pathfinding hints']):
                if struct.unpack_from('<h', raw)[0] != 5 or not struct.unpack_from('<H', raw, 12)[0]: continue
                vertices = graph.vertex_indices(raw)
                if any(v >= len(rows['vertices']) for v in vertices): raise PendingEdit('Invalid hoist vertex reference.')
                lower, ledge, direction = (struct.unpack('<3f', rows['vertices'][v]) for v in vertices)
                if dist(lower[:2], start[:2]) < .001 and abs(lower[2]-start[2]) < .7 and dist(outward, direction) < .001:
                    matches.append(index)
            if len(matches) > count or owned.intersection(matches):
                raise PendingEdit('Overlapping authored and model climb routes cannot be identified safely.')
            owned.update(matches)
        return owned

    def climb(self, hint, lookup, deadline):
        """Mirror Reach 1ff130: two floors, upper ledge trace, hoist mask."""
        start, end = tags.validated_points(hint.points, 'CLIMB')
        distance = sum((end[i]-start[i])**2 for i in (0, 1))**.5
        direction = ((start[0]-end[0])/distance, (start[1]-end[1])/distance, 0.)
        hits = [floor_sector(self.session, (*p[:2], p[2]+.25), .65, deadline, self.expected) for p in (start, end)]
        if not all(lookup.check(hit, hint.bsps[0]) for hit in hits): return None
        lower, upper = hits
        p = self.process; slot = p.sapien_sync_callback+native.SCRATCH+0x600
        raw = bytearray(128)
        struct.pack_into('<3fhh4ff', raw, 0, *upper.position, -1, upper.bsp, *direction, distance, end[2]-start[2])
        p.write(slot, bytes(raw))
        valid, mask = native.exchange(self.session, self.expected, self.path_guards+self.loaded_guards, [], deadline,
            operations=[(15, slot, upper.bsp | upper.sector << 16, slot+16, slot+48),
                        (16, slot+32, tags.options('forced_hoist_height_enum').index(hint.height), 0, 0)])
        raw = p.read(slot+48, 32)
        bsp, target = struct.unpack_from('<hh', raw, 16)
        if not valid or not raw[0] or bsp != upper.bsp or not 0 <= target < len(self.graphs[bsp]['sectors']) or not mask:
            return None
        if target == lower.sector: return None
        return graph.Connection(lower.sector, target, (lower.position, struct.unpack_from('<3f', raw, 4), direction), mask & 7)

    def apply(self, edit, deadline):
        self.check()
        native.require_ready(self.process)
        if edit == self.accepted: return ''
        doc = self.document_for(edit.revision)
        before_revision = graph.revision(doc)
        before = tags.catalog(doc).hints
        if tags.needs_build(before, edit):
            raise RebuildRequired('Moving hints and giant rails need Save Scenario Tag and Rebuild AI Navigation.')
        current = tuple(hint for hint in self.current_catalog.hints.values() if tags.build_required(hint))
        if current != tuple(hint for hint in before.values() if tags.build_required(hint)):
            raise RebuildRequired('Rebuild AI Navigation and reload Live View to apply the saved moving hints or giant rails.')
        try:
            tags.stage(doc, edit)
            catalog = tags.catalog(doc)
            def by_bsp(catalog):
                return {(bsp, kind): [h for h in catalog.hints.values() if bsp in h.bsps and h.kind == kind]
                        for bsp in range(len(catalog.bsps)) for kind in ('JUMP', 'CLIMB')}
            old, new = by_bsp(self.current_catalog), by_bsp(catalog)
            affected = {bsp for bsp in old.keys() | new.keys() if old.get(bsp) != new.get(bsp)}
            graph.apply_rows(doc, {bsp: self.graphs[bsp] for bsp, _ in affected if bsp in self.graphs})
            compiled = self.generate(doc, deadline, affected)
        except (ValueError, IndexError, KeyError) as exc: raise PendingEdit(str(exc)) from exc
        groups = block(doc.tag.root(), tags.HINTS)
        authored = {name: [bytes(row.raw) for row in block(groups[0], name)] if len(groups) else []
                    for name, _, _ in tags.AUTHORED}
        jobs = []
        if not self.group:
            if any(authored.values()):
                node = tree.from_tag(self.layout, groups[0], 'user_hint_block')
                jobs.append((self.root+0x404, 132, [node]))
        else:
            for name, at, size in tags.AUTHORED:
                if authored[name] != self.authored[name]: jobs.append((self.group+at, size, authored[name]))
        changed_bsps = []
        for bsp, values in compiled.items():
            if bsp >= len(self.path_headers): raise PendingEdit('Loaded navigation differs from the saved scenario.')
            for name, at, size in (('sectors', 0, 8), ('vertices', 48, 12), ('pathfinding hints', 72, 20)):
                if values[name] != self.graphs[bsp][name]:
                    jobs.append((self.path_headers[bsp]+at, size, values[name]))
                    changed_bsps.append(bsp)
        if jobs:
            guards = native.pack_guards(self.hint_guards+self.path_guards+self.loaded_guards+
                                        [g for bsp in set(changed_bsps) for g in self.graph_guards[bsp]])
            if len(guards)+3*len(jobs) > native.MAX_ROWS: raise PendingEdit('Navigation exceeds the live transaction limit.')
            p = self.process
            headers = [p.read(address,12) for address,_,_ in jobs]
            arena = Arena(self,capacity=len(jobs))
            try:
                staged = arena.allocate_many(((len(rows),size,old[8:],65536) for (_,size,rows),old in zip(jobs,headers)),deadline)
                for item,(_,_,rows) in zip(staged,jobs):
                    if rows and isinstance(rows[0],tree.Node):self.staging.fill([(item.slot,rows)],deadline)
                    elif rows:arena.write(item.address,b''.join(rows))
                writes = [(address,old,item.header) for (address,_,_),old,item in zip(jobs,headers,staged)]
                native.exchange(self.session, self.expected, guards+arena.guards, writes, deadline,
                                hint_refresh=(None,()) if changed_bsps else None, refresh_navigation=True)
                for item,old in zip(staged,headers):arena.published(item,old)
            finally:
                arena.close(deadline)
            try:
                self.check()
                self.capture()
                self.objectives.rebind(); self.objectives.tree.capture()
                ai = getattr(self.objectives, 'ai', None)
                if ai: ai.bind(ai.model)
                air=getattr(self.session,'sapien_authoring_state',{}).get('air_hints')
                if air:
                    # A first jump/climb creates the shared hint group. Its air
                    # blocks were absent, and remain empty in that new group.
                    if not air.group:air.guards=[]
                    air.capture()
            except Exception:
                p.sapien_sync_uncertain=True
                raise
        self.accepted = edit
        self.climb_slots = self.next_climb_slots
        self.current_catalog = catalog
        self.owned_bsps.update(compiled)
        # Save includes earlier acknowledged edits to other BSPs, and an undo
        # to the original draft after a disk save. It is not just the last delta.
        self.prepared = (before_revision, {bsp: self.graphs[bsp] for bsp in self.owned_bsps})
        if jobs:
            warning = f' {self.unattached} climb hint(s) have no walkable ledge connection.' if self.unattached else ''
            return 'Navigation hints synced; running AI preserved.'+warning
        return ''
