"""Guarded flying-AI hint swaps, with native compilation on detached blocks."""
from copy import copy
from pathlib import Path
import struct

from .sapien_authoring import Memory
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from ..tags import scenario_air_hints as tags
from ..tags.scenario_ai import block, value
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


def flight_rows(doc):
    """Retain distinct unnamed/duplicate areas without inventing assignments."""
    result = {}; occurrences = {}
    for _, _, zone, area in tags.area_rows(doc):
        key = value(zone, 'name'), value(area, 'name')
        index = occurrences.get(key, 0); occurrences[key] = index + 1
        result[(*key, index)] = tuple(bytes(r.raw) for r in block(area, 'flight_hints'))
    return result


class AirHints(Memory):
    def __init__(self, session, root, source):
        super().__init__(session); native.require_ready(self.process)
        self.layout = Layout(); self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        with read_only_tags(): self.document = ScenarioDocument(Path(root)/source, tags_root=root, game='reach', must_exist=True)
        self.current = tags.catalog(self.document); self.accepted = self.prepared = None
        from .sapien_hint_state import Identities
        self.identities=Identities(self.current)
        self.documents = {self.current.revision: self.document.tag.write_to_bytes()}
        self.initial = True
        self.capture()
        self.flight_rows = flight_rows(self.document)

    def capture(self):
        groups, guards = self.block(self.root+0x404, 132, 1)
        group = groups[0] if groups else 0; nodes = {}
        for kind, (_, at, definition) in tags.BLOCKS.items():
            rows, more = self.block(group+at, self.layout.schema['structs'][definition]['size'], 65536) if group else ([], [])
            guards.extend(more)
            nodes[kind] = [tree.read(self, a, definition, guards) for a in rows]
        if hasattr(self, 'guards'):
            # Existing expected bytes must be checked before recapturing, or
            # an outside Sapien edit could silently become our new baseline.
            for address, expected in self.guards:
                if self.process.read(address, len(expected)) != expected: raise PendingEdit('Flying-AI hints changed in Sapien. Reload before editing.')
        self.group, self.nodes, self.guards = group, nodes, guards

    def verify_initial(self, deadline):
        """Refuse an attach over independently edited native hints."""
        groups = block(self.document.tag.root(), tags.GROUP)
        if not len(groups):
            if any(self.nodes.values()): raise PendingEdit('Loaded hints differ from disk. Reload Live View.')
            self.initial = False
            return
        group = groups[0]
        names = [h.name for h in self.current.rows if h.kind == 'SPLINE']
        self.staging.intern(names, deadline)
        def check(node, row):
            expected = tree.from_tag(self.layout, row, node.definition)
            for path, at, length, spec in tree.fields(self.layout, node.definition):
                name = path[-1]
                if name in {'spline_count', 'zone_index', 'area_index', 'segment arc length', 'volume intersect points'}: continue
                if spec['type'] == 'block':
                    children = block(row, name)
                    if len(children) != len(node.children[path]): raise PendingEdit('Loaded hints differ from disk. Save or reload Sapien first.')
                    for n, r in zip(node.children[path], children): check(n, r)
                elif spec['type'] == 'string_id':
                    if struct.unpack_from('<I', node.raw, at)[0] != self.staging.strings[value(row,name) or '']:
                        raise PendingEdit('Loaded hint names differ from disk. Reload Live View.')
                elif spec['type'] not in {'pad','skip'} and node.raw[at:at+length] != expected.raw[at:at+length]:
                    raise PendingEdit('Loaded flying-AI hints differ from disk. Reload Live View.')
        for kind, (name, _, _) in tags.BLOCKS.items():
            rows = block(group, name)
            if len(rows) != len(self.nodes[kind]): raise PendingEdit('Loaded hint count differs from disk. Reload Live View.')
            for node, row in zip(self.nodes[kind], rows): check(node, row)
        self.initial = False

    def document_for(self, revision):
        if revision not in self.documents:
            with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root, game='reach', must_exist=True) as doc:
                if tags.catalog(doc).revision != revision: raise PendingEdit('Flying-AI hints changed on disk. Reload the editor.')
                self.documents[revision] = doc.tag.write_to_bytes()
        doc = copy(self.document); doc._tag = doc.api.TagFile.read_from_bytes(self.documents[revision]); return doc

    def apply(self, edit, deadline):
        self.check()
        native.require_ready(self.process)
        if edit == self.accepted: return ''
        if self.initial: self.verify_initial(deadline)
        planned,spline_map=self.identities.plan(edit.before,edit.after)
        from .sapien_hint_state import persisted
        if persisted(tags.values(edit.after)) == persisted(tags.values(self.current)) and planned.keys==self.identities.keys:
            self.accepted = edit
            self.current=edit.after;self.identities=planned
            if self.prepared is not None:self.prepared=dict(self.prepared,values=tags.values(edit.after))
            return ''
        doc = self.document_for(edit.before.revision)
        try: tags.stage(doc, edit, preparing=True)
        except ValueError as exc: raise PendingEdit(str(exc)) from exc
        for address, expected in self.guards:
            if self.process.read(address, len(expected)) != expected: raise PendingEdit('Flying-AI hints changed in Sapien. Reload before editing.')
        groups = block(doc.tag.root(), tags.GROUP)
        # Undo can restore an originally absent group after hints were added.
        group = groups[0] if len(groups) else groups[groups.add()]
        p = self.process
        arena = Arena(self,capacity=len(tags.BLOCKS)+128,prefix_bytes=132 if self.group else 0)
        staged = []
        try:
            if self.group:
                # The compiler expects a user-hint structure containing the
                # staged blocks. It borrows the other blocks from the live
                # group. Only the registered air headers own allocations.
                staged_group = arena.slots
                arena.write(staged_group,p.read(self.group,132))
                jobs = []
                for name,at,definition in tags.BLOCKS.values():
                    stride = self.layout.schema['structs'][definition]['size']
                    rows = [tree.from_tag(self.layout, r, definition) for r in block(group, name)]
                    jobs.append((at,p.read(self.group+at,12),stride,rows))
                items = arena.allocate_many(((len(rows),stride,old[8:],65536) for _,old,stride,rows in jobs),deadline,
                                            headers=(staged_group+at for at,_,_,_ in jobs))
                self.staging.fill([(item.slot,rows) for item,(_,_,_,rows) in zip(items,jobs)],deadline)
                staged.extend((item,self.group+at,old) for item,(at,old,_,_) in zip(items,jobs))
            else:
                address = self.root+0x404
                old = p.read(address,12)
                item = arena.allocate(1,132,old[8:],deadline,limit=1)
                self.staging.fill([(item.slot,[tree.from_tag(self.layout,group,'user_hint_block')])],deadline)
                staged_group = item.address
                staged.append((item,address,old))
            operations = []
            for i in range(len(block(group, 'spline hints'))):
                operations.extend(((22, staged_group, i, 0, 0), (23, staged_group, i, 0, 0)))
            operations.append((24, staged_group, 0, 0, 0))
            for i in range(len(block(group, 'volume avoidance hints'))): operations.append((25, self.root, staged_group, i, 0))
            self.staging.operations(operations, deadline)
            compiled = {}
            for kind, (_, at, definition) in tags.BLOCKS.items():
                addresses, _ = self.block(staged_group+at, self.layout.schema['structs'][definition]['size'], 65536)
                compiled[kind] = [tree.read(self, a, definition, []) for a in addresses]
            # Explicit area assignments are remapped in the same transaction
            # as flight indices. Do not replace zones or their firing points.
            zones, zone_guards = self.block(self.root+0x3a4, 64, 65536)
            area_headers = {}; occurrences = {}; next_flights = {}
            for zi, z in enumerate(zones):
                zone_name = self.process.read(z,32); zone_guards.append((z,zone_name))
                areas, more = self.block(z+48, 168, 65536); zone_guards.extend(more)
                for ai, a in enumerate(areas):
                    area_name = self.process.read(a,32); zone_guards.append((a,area_name))
                    key=(zone_name.split(b'\0')[0].decode('utf-8'),area_name.split(b'\0')[0].decode('utf-8'))
                    index = occurrences.get(key, 0); occurrences[key] = index + 1
                    area_headers[(*key, index)] = a+96
            flights = [h for h in edit.after.rows if h.kind=='FLIGHT']
            if any(pair not in occurrences for h in flights for pair in h.areas): raise PendingEdit('An assigned AI area was renamed or deleted. Update flight assignments.')
            desired_refs = flight_rows(doc)
            flight_jobs = []
            for key, header in area_headers.items():
                rows = desired_refs.get(key, ())
                addresses, more = self.block(header, 8, 10); zone_guards.extend(more)
                current = tuple(self.process.read(a, 8) for a in addresses)
                if current != self.flight_rows.get(key, ()):
                    raise PendingEdit('Flight-area assignments changed outside this editor. Reload navigation.')
                next_flights[key] = tuple(rows)
                if rows == current: continue
                zone_guards.extend(zip(addresses, current))
                flight_jobs.append((header,p.read(header,12),rows))
            if len(flight_jobs)>128:raise PendingEdit('Too many flight-area changes in one edit.')
            items = arena.allocate_many(((len(rows),8,old[8:],10) for _,old,rows in flight_jobs),deadline)
            for item,(address,old,rows) in zip(items,flight_jobs):
                if rows:arena.write(item.address,b''.join(rows))
                staged.append((item,address,old))
            # The compiler may replace children in the temporary group.
            # Snapshot the final headers before publishing their ownership.
            writes = [(address,old,p.read(item.slot,12)) for item,address,old in staged]
            guards = native.pack_guards(self.guards+zone_guards)
            guards.extend((item.slot,new) for (item,_,_),(_,_,new) in zip(staged,writes))
            try:
                native.exchange(self.session, self.expected, guards, writes, deadline,
                                hint_refresh=spline_map, refresh_navigation=True)
            except native.HintReferenceChanged as exc:raise PendingEdit(str(exc)) from exc
            for item,_,old in staged:arena.published(item,old)
        finally:
            arena.close(deadline)
        try:
            self.check()
            self.guards = []; self.capture()
            self.flight_rows = next_flights
            self.prepared = dict(values=tags.values(edit.after),
                volumes=[struct.unpack_from('<3h', n.raw, 38) for n in compiled['AVOIDANCE']],
                splines=[(tuple(struct.unpack_from('<f', p.raw, 28)[0] for p in n.children[('control points',)]),
                          tuple((struct.unpack_from('<h', p.raw)[0], struct.unpack_from('<3f', p.raw, 4), struct.unpack_from('<3f', p.raw, 16))
                                for p in n.children[('volume intersect points',)])) for n in compiled['SPLINE']])
            state = getattr(self.session, 'sapien_authoring_state', {})
            objectives = state.get('objectives')
            if objectives: objectives.rebind(); objectives.tree.capture()
            navigation = state.get('navigation')
            if navigation:
                navigation.capture()
                navigation.capture_external(replace_definition='user_hint_volume_avoidance_struct')
            ai = state.get('ai')
            if ai: ai.bind(ai.model)
            jumps = state.get('jumps')
            if jumps: jumps.capture()
        except Exception:
            p.sapien_sync_uncertain=True
            raise
        self.current = edit.after; self.accepted = edit;self.identities=planned
        return 'Flying-AI routes synced; actors and command scripts preserved.'
