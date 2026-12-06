"""Reach jump/climb geometry and navigation connections, committed together."""
from collections import Counter, defaultdict, deque
from contextlib import ExitStack
from copy import copy
from dataclasses import replace
import struct

from .sapien_authoring import Memory
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_reference_frames import FramePublication
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from .sapien_navigation import floor_sector
from ..tags import scenario_jump_hints as tags, scenario_jump_connections as graph
from ..tags.scenario_ai import block
from ..tags.scenario_floor_points import SurfaceLookup
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags import scenario_reference_frames as frames


# The validated Reach line and quad layouts use a 16-byte record per endpoint.
FRAME_FIELDS = {tags.LINES: (16, 32), tags.QUADS: (16, 32, 48, 64)}


def world_scopes(catalog):
    return {(bsp, kind): tuple(h for h in catalog.hints.values() if not tags.build_required(h)
                              and bsp in h.bsps and h.kind == kind)
            for bsp in range(len(catalog.bsps)) for kind in ('JUMP', 'CLIMB')}


def moving_values(catalog):
    # Live and disk can assign different slots to a shared frame.
    return Counter(replace(hint, references=tuple(index >= 0 for index in hint.references))
                   for hint in catalog.hints.values() if tags.build_required(hint))


def blocked_scopes(catalog):
    cross_bsp = {hint.kind for hint in catalog.hints.values() if hint.bsps[0] != hint.bsps[1]}
    return set(catalog.unsupported) | cross_bsp


class JumpHints(Memory):
    def __init__(self, session, objectives):
        super().__init__(session)
        self.layout, self.objectives = Layout(), objectives
        self.document = objectives.document
        self.current_catalog = tags.catalog(self.document)
        self.baselines = {self.current_catalog.revision: self.document.tag.write_to_bytes()}
        self.loaded_frames = frames.catalog(self.document)
        self.compiled_world = world_scopes(self.current_catalog)
        self.compiled_moving = moving_values(self.current_catalog)
        self.compiled_blocked = blocked_scopes(self.current_catalog)
        self.rebuild_required = False
        self.accepted = self.prepared = None
        self.owned_bsps = set()
        self.climb_slots = {}
        self.staging = object.__new__(tree.Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        for name, definition in ((tags.LINES, 'user_hint_line_segment_block'),
                                 (tags.QUADS, 'user_hint_parallelogram_block')):
            selectors = tuple(at for label, at, size, _ in self.layout.fields(definition)
                              if label.startswith('reference frame ') and size == 2)
            if selectors != FRAME_FIELDS[name]:
                raise PendingEdit('The Reach hint reference-frame layout could not be verified.')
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
        self.capture_authoring()
        self.capture_navigation()

    def capture_authoring(self):
        groups, guards = self.block(self.root+0x404, 132, 1)
        self.group = groups[0] if groups else None
        self.authored = {}
        if groups:
            for name, at, size in tags.AUTHORED:
                self.authored[name] = self.flat(groups[0]+at, size, guards)
        self.hint_guards = guards
        self.capture_rails()

    def capture_navigation(self):
        self.path_headers, self.path_guards = self.block(self.root+0x3f8, 148, 16)
        self.graphs, self.graph_guards = {}, {}
        for bsp, header in enumerate(self.path_headers):
            guards = []
            self.graphs[bsp] = {name: tuple(self.flat(header+at, size, guards)) for name, at, size in
                               (('sectors', 0, 8), ('vertices', 48, 12), ('pathfinding hints', 72, 20))}
            self.graph_guards[bsp] = guards

    def capture_rails(self):
        # Climb edits can reuse a line slot only while its rail consumers are unchanged.
        self.rails = []
        self.rail_guards = []
        self.giants_header = self.rails_header = None
        if self.group is None:
            return
        giants_at = next(at for name, at, _, _ in self.layout.fields('user_hint_block') if name == tags.GIANTS)
        self.giants_header = self.group+giants_at
        giants, guards = self.block(self.giants_header, self.layout.schema['structs']['user_hint_giant_block']['size'], 1)
        self.rail_guards = guards
        if giants:
            rails_at = next(at for name, at, _, _ in self.layout.fields('user_hint_giant_block') if name == tags.RAILS)
            self.rails_header = giants[0]+rails_at
            self.rails = self.flat(self.rails_header, self.layout.schema['structs']['user_hint_giant_rail_block']['size'], guards)

    def document_for(self, edit):
        revision = edit.revision
        if revision not in self.baselines:
            self.remember_saved(revision)
        doc = copy(self.document)
        doc._tag = doc.api.TagFile.read_from_bytes(self.baselines[revision])
        table = frames.catalog(doc)
        if any(0 <= slot < frames.DRAFT_FRAME and frames.identity(table, slot) != binding
               for hint in edit.changed.values() for slot, binding in zip(hint.references, hint.bindings)):
            # Another editor may have saved a frame without changing the hint revision.
            self.remember_saved(revision)
            doc._tag = doc.api.TagFile.read_from_bytes(self.baselines[revision])
        return doc

    def remember_saved(self, revision):
        with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root,
                                                game='reach', must_exist=True) as doc:
            if not tags.matches_revision(doc, revision):
                raise PendingEdit('Navigation hints changed on disk; reload the hint editor.')
            self.baselines[revision] = doc.tag.write_to_bytes()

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
        groups = Counter(h.points for h in self.compiled_world.get((bsp, 'CLIMB'), ()))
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

    def empty_group(self, definition):
        children = {path: [] for path, _, _, spec in tree.fields(self.layout, definition) if spec['type'] == 'block'}
        stride = self.layout.schema['structs'][definition]['size']
        return tree.Node(definition, bytearray(stride), children)

    def leaf_nodes(self, parent, field, payloads):
        definition = next(self.layout.child(spec) for name, _, _, spec in self.layout.fields(parent) if name == field)
        return [tree.Node(definition, bytearray(raw)) for raw in payloads]

    def append_rails(self, group, rails):
        giant = self.empty_group('user_hint_giant_block')
        giant.children[(tags.RAILS,)] = self.leaf_nodes(giant.definition, tags.RAILS, rails)
        if group is not None:
            group.children[(tags.GIANTS,)] = [giant]
        return giant

    def authoring_jobs(self, doc):
        groups = block(doc.tag.root(), tags.HINTS)
        authored = {name: [bytes(row.raw) for row in block(groups[0], name)] if len(groups) else []
                    for name, _, _ in tags.AUTHORED}
        rails = [bytes(row.raw) for row in tags.rail_rows(groups[0])] if len(groups) else []
        table = frames.catalog(doc)
        selectors = {}
        for name, offsets in FRAME_FIELDS.items():
            for raw in authored[name]:
                for offset in offsets:
                    slot, = struct.unpack_from('<h', raw, offset)
                    if slot == -1:
                        continue
                    if not 0 <= slot < len(table) or table[slot] is None:
                        raise PendingEdit('A navigation geometry row has an unresolved reference frame.')
                    selectors[slot] = table[slot]
        wanted = tuple(dict.fromkeys(selectors.values()))
        publication = (FramePublication(self, wanted, may_add=set(wanted).difference(self.loaded_frames), document=doc)
                       if wanted else None)
        live_slots = {}
        if publication:
            by_frame = dict(zip(wanted, publication.slots, strict=True))
            live_slots = {slot: slot if slot < len(publication.layout) and publication.layout[slot] == frame else by_frame[frame]
                          for slot, frame in selectors.items()}
        for name, offsets in FRAME_FIELDS.items():
            for row, raw in enumerate(authored[name]):
                payload = bytearray(raw)
                for offset in offsets:
                    slot, = struct.unpack_from('<h', raw, offset)
                    if slot != -1:
                        struct.pack_into('<h', payload, offset, live_slots[slot])
                authored[name][row] = bytes(payload)
        # Keep the runtime quad mask and opaque rail padding on retained rows.
        for rows, old, width in ((authored[tags.QUADS], self.authored.get(tags.QUADS, ()), 68),
                                 (rails, self.rails, 2)):
            tails = defaultdict(deque)
            for raw in old:
                tails[raw[:width]].append(raw[width:])
            for i, raw in enumerate(rows):
                if tail := tails.get(raw[:width]):
                    rows[i] = raw[:width] + tail.popleft()
        jobs = []
        if self.group is None:
            if any(authored.values()) or rails:
                group = self.empty_group('user_hint_block')
                for name, rows in authored.items():
                    group.children[(name,)] = self.leaf_nodes(group.definition, name, rows)
                if rails:
                    self.append_rails(group, rails)
                jobs.append((self.root+0x404, 132, [group]))
        else:
            for name, at, size in tags.AUTHORED:
                if authored[name] != self.authored[name]:
                    jobs.append((self.group+at, size, authored[name]))
            if rails != self.rails:
                if self.rails_header is None:
                    giant = self.append_rails(None, rails)
                    jobs.append((self.giants_header, len(giant.raw), [giant]))
                else:
                    jobs.append((self.rails_header, 4, rails))
        return jobs, publication

    def apply(self, edit, deadline):
        self.check()
        native.require_ready(self.process)
        if edit == self.accepted: return ''
        doc = self.document_for(edit)
        before_revision = graph.revision(doc)
        try:
            tags.stage(doc, edit)
            catalog = tags.catalog(doc)
            jobs, publication = self.authoring_jobs(doc)
        except (ValueError, IndexError, KeyError) as exc: raise PendingEdit(str(exc)) from exc
        desired = world_scopes(catalog)
        affected = {scope for scope in self.compiled_world.keys() | desired.keys()
                    if self.compiled_world.get(scope) != desired.get(scope)}
        protected = self.compiled_blocked | blocked_scopes(catalog)
        refresh = {scope for scope in affected if scope[1] not in protected}
        compiled, graph_issue = {}, ''
        self.loaded_guards = []
        self.next_climb_slots = dict(self.climb_slots)
        self.unattached = 0
        if refresh:
            try:
                graph.apply_rows(doc, {bsp: self.graphs[bsp] for bsp, _ in refresh if bsp in self.graphs})
                compiled = self.generate(doc, deadline, refresh)
            except (PendingEdit, ValueError) as exc:
                graph_issue = str(exc)
                refresh.clear()
                self.loaded_guards = []
                self.next_climb_slots = dict(self.climb_slots)
        rebuild_required = bool(affected - refresh or moving_values(catalog) != self.compiled_moving)
        changed_bsps = []
        for bsp, values in compiled.items():
            if bsp >= len(self.path_headers): raise PendingEdit('Loaded navigation differs from the saved scenario.')
            for name, at, size in (('sectors', 0, 8), ('vertices', 48, 12), ('pathfinding hints', 72, 20)):
                if values[name] != self.graphs[bsp][name]:
                    jobs.append((self.path_headers[bsp]+at, size, values[name]))
                    changed_bsps.append(bsp)
        if jobs or publication and publication.append:
            created_group = self.group is None
            guards = native.pack_guards(self.hint_guards+self.rail_guards+self.path_guards+self.loaded_guards+
                                        [g for bsp in set(changed_bsps) for g in self.graph_guards[bsp]])
            p = self.process
            headers = [p.read(address,12) for address,_,_ in jobs]
            with ExitStack() as stack:
                writes = []
                if jobs:
                    arena = Arena(self,capacity=len(jobs))
                    stack.callback(arena.close, deadline)
                    staged = arena.allocate_many(((len(rows),size,old[8:],65536) for (_,size,rows),old in zip(jobs,headers)),deadline)
                    for item,(_,_,rows) in zip(staged,jobs,strict=True):
                        if rows and isinstance(rows[0],tree.Node):self.staging.fill([(item.slot,rows)],deadline)
                        elif rows:arena.write(item.address,b''.join(rows))
                    writes = [(address,old,item.header) for (address,_,_),old,item in zip(jobs,headers,staged,strict=True)]
                    guards.extend(arena.guards)
                if publication:
                    stack.enter_context(publication.stage(deadline))
                    guards.extend(publication.guards)
                    if publication.write:
                        writes.append(publication.write)
                native.exchange(self.session, self.expected, native.pack_guards(guards), writes, deadline,
                                hint_refresh=(None,()) if changed_bsps else None, refresh_navigation=bool(changed_bsps),
                                frame_append=publication.append if publication else None)
                if publication:
                    publication.published = True
                if jobs:
                    for item,old in zip(staged,headers,strict=True):arena.published(item,old)
            try:
                self.check()
                self.capture_authoring()
                if changed_bsps:
                    self.capture_navigation()
                    self.objectives.rebind(); self.objectives.tree.capture()
                    ai = getattr(self.objectives, 'ai', None)
                    if ai: ai.bind(ai.model)
                air=getattr(self.session,'sapien_authoring_state',{}).get('air_hints')
                if created_group and air:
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
        self.compiled_world.update((scope, desired.get(scope, ())) for scope in refresh)
        self.owned_bsps.update(compiled)
        self.rebuild_required = rebuild_required
        # Save includes earlier acknowledged edits to other BSPs, and an undo
        # to the original draft after a disk save. It is not just the last delta.
        self.prepared = (before_revision, {bsp: self.graphs[bsp] for bsp in self.owned_bsps})
        if rebuild_required:
            detail = f' {graph_issue}' if graph_issue else ''
            return 'Authored navigation hints synced. Rebuild AI Navigation to apply the remaining route changes.'+detail
        if jobs:
            warning = f' {self.unattached} climb hint(s) have no walkable ledge connection.' if self.unattached else ''
            return 'Navigation hints synced; running AI preserved.'+warning
        return ''
