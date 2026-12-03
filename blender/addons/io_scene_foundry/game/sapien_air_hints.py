"""Guarded flying-AI hint swaps, with native compilation on detached blocks."""
from copy import copy
from dataclasses import replace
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


def route_shapes(catalog):
    from .sapien_hint_state import persisted
    return persisted(tags.values(replace(catalog, rows=tuple(replace(h, areas=()) for h in catalog.rows))))


def source_layout(catalog):
    return catalog.revision, catalog.areas, catalog.layout, catalog.flight_slots


def saved_area_identities(layout, zone_ids):
    occurrences = {}
    result = {}
    for zi, (zone_name, areas) in enumerate(layout):
        for ai, (area_name, _) in enumerate(areas):
            pair = zone_name, area_name
            occurrence = occurrences.get(pair, 0)
            occurrences[pair] = occurrence + 1
            result[(*pair, occurrence)] = zone_ids[zi]['areas'][ai]
    return result


def active_area_identities(navigation):
    result = []
    for zone in navigation.live_ids:
        if zone.get('active', True):
            active = set(zone.get('active_areas', zone['areas']))
            result.extend(uid for uid in zone['areas'] if uid in active)
    return result


def compact_volume_areas(rows, navigation):
    """Generated avoidance assignments use retained live slots; tags use compact slots."""
    zones = {zone['key']: i for i, zone in enumerate(navigation.file_ids)}
    areas = {uid: (zi, ai) for zi, zone in enumerate(navigation.file_ids) for ai, uid in enumerate(zone['areas'])}
    result = []
    for count, zi, ai in rows:
        if not 0 <= zi < len(navigation.live_ids):
            result.append((count, -1, -1))
            continue
        zone = navigation.live_ids[zi]
        if ai < 0:
            result.append((count, zones.get(zone['key'], -1), -1))
        elif ai < len(zone['areas']):
            result.append((count, *areas.get(zone['areas'][ai], (-1, -1))))
        else:
            result.append((count, -1, -1))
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
        self.documents = {source_layout(self.current): self.document.tag.write_to_bytes()}
        self.area_space = self.current.areas
        self.initial = True
        self.capture()
        self.flight_rows = flight_rows(self.document)
        self.flight_by_identity = None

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

    def document_for(self, catalog):
        space = source_layout(catalog)
        if space not in self.documents:
            with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root, game='reach', must_exist=True) as doc:
                actual = tags.catalog(doc)
                if source_layout(actual) != space:
                    raise PendingEdit('Flying-AI hints or their area references changed on disk. Reload the editor.')
                self.documents[space] = doc.tag.write_to_bytes()
        doc = copy(self.document); doc._tag = doc.api.TagFile.read_from_bytes(self.documents[space]); return doc

    def area_headers(self):
        zones, guards = self.block(self.root+0x3a4, 64, 65536)
        navigation = getattr(self.session, 'sapien_authoring_state', {}).get('navigation')
        if navigation and len(navigation.live_ids) != len(zones):
            raise PendingEdit('Wait for the AI zone table to finish syncing.')
        headers, occurrences = {}, {}
        for zi, address in enumerate(zones):
            identity = navigation.live_ids[zi] if navigation else None
            if identity and not identity.get('active', True):
                continue
            name = self.process.read(address, 32)
            guards.append((address, name))
            areas, more = self.block(address+48, 168, 65536)
            guards.extend(more)
            if identity and len(identity['areas']) != len(areas):
                raise PendingEdit('Wait for the AI area table to finish syncing.')
            active = set(identity.get('active_areas', identity['areas'])) if identity else None
            for ai, address in enumerate(areas):
                if active is not None and identity['areas'][ai] not in active:
                    continue
                label = self.process.read(address, 32)
                guards.append((address, label))
                pair = name.split(b'\0')[0].decode(), label.split(b'\0')[0].decode()
                index = occurrences.get(pair, 0)
                occurrences[pair] = index + 1
                headers[(*pair, index)] = address + 96
        return headers, guards

    def rebind_saved_areas(self, before):
        from .sapien_hint_state import token
        if route_shapes(self.current) != route_shapes(before):
            raise PendingEdit('Finish syncing flight route changes before refreshing their saved AI areas.')
        expected = flight_rows(self.document_for(before))
        headers, _ = self.area_headers()
        if headers.keys() != expected.keys():
            raise PendingEdit('Wait for the saved AI area layout to finish syncing.')
        for key, header in headers.items():
            addresses, _ = self.block(header, 8, 10)
            if tuple(self.process.read(at, 8) for at in addresses) != expected[key]:
                raise PendingEdit('Flight-area references differ between Sapien and the saved area layout. Reload Live View.')
        self.flight_rows = expected
        self.identities.spaces[token(before)] = dict(zip((h.uid for h in before.rows), self.identities.keys, strict=True))
        self.current = self.identities.current = before
        self.area_space = before.areas
        self.prepared = None

    def apply(self, edit, deadline):
        self.check()
        native.require_ready(self.process)
        if edit == self.accepted: return ''
        if self.initial: self.verify_initial(deadline)
        if self.area_space != edit.before.areas:
            from .sapien_hint_state import token
            navigation = getattr(self.session, 'sapien_authoring_state', {}).get('navigation')
            if navigation and self.flight_by_identity is not None and token(edit.before) in self.identities.spaces:
                # Undo across Save can return to a known source whose current
                # Blender projection differs from both disk and live area names.
                self.document_for(edit.before)
                self.area_space = edit.before.areas
            else:
                self.rebind_saved_areas(edit.before)
        planned,spline_map=self.identities.plan(edit.before,edit.after)
        from .sapien_hint_state import persisted
        if (edit.after.areas == self.current.areas
                and persisted(tags.values(edit.after)) == persisted(tags.values(self.current)) and planned.keys==self.identities.keys):
            self.accepted = edit
            self.current=edit.after;self.identities=planned
            if self.prepared is not None:self.prepared=dict(self.prepared,values=tags.values(edit.after))
            return ''
        navigation = getattr(self.session, 'sapien_authoring_state', {}).get('navigation')
        retired = navigation and any(not zone.get('active', True) or zone.get('active_areas', zone['areas']) != zone['areas']
                                     for zone in navigation.live_ids)
        if retired and (route_shapes(self.current) != route_shapes(edit.after) or planned.keys != self.identities.keys):
            # Retired areas still own links to physical flight indices for Undo.
            raise PendingEdit('Reopen the compact saved navigation before changing route geometry or order. Area assignments can still be edited.')
        area_headers, zone_guards = self.area_headers()
        live_areas = tuple(key[:2] for key in area_headers)
        doc = self.document_for(edit.before)
        stage_edit = edit
        if edit.navigation:
            if not navigation:
                raise PendingEdit('Wait for the Blender navigation draft to finish syncing.')
            try:
                tags.project_document(doc, edit.navigation)
                stage_edit = tags.after_navigation(doc, edit)
            except (IndexError, ValueError) as exc:
                raise PendingEdit(str(exc)) from exc
        expected_rows = self.flight_rows
        live_keys = None
        if navigation:
            if self.flight_by_identity is None:
                ids = saved_area_identities(edit.before.layout, navigation.spaces[navigation.source_revision])
                if ids.keys() != self.flight_rows.keys():
                    raise PendingEdit('Wait for the original AI area assignments to finish syncing.')
                self.flight_by_identity = {uid: self.flight_rows[key] for key, uid in ids.items()}
            live_keys = dict(zip(area_headers, active_area_identities(navigation), strict=True))
            expected_rows = {key: self.flight_by_identity.get(uid, ()) for key, uid in live_keys.items()}
        if live_areas != stage_edit.before.areas:
            # An assignment to a retained area can accompany unrelated new or
            # renamed areas. Geometry compilation and moved references need the
            # saved namespace. Empty new areas have no links to displace.
            if (edit.navigation or not navigation or tuple(h.uid for h in edit.before.rows) != tuple(h.uid for h in edit.after.rows)
                    or route_shapes(edit.before) != route_shapes(edit.after)
                    or any(rows and key not in area_headers for key, rows in self.flight_rows.items())):
                raise PendingEdit('Save the AI zone and area changes before editing flight routes.')
        try: tags.stage(doc, stage_edit, preparing=True)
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
            occurrences = {key[:2] for key in area_headers}
            next_flights = {}
            flights = [h for h in edit.after.rows if h.kind=='FLIGHT']
            if any(pair not in occurrences for h in flights for pair in h.areas): raise PendingEdit('An assigned AI area was renamed or deleted. Update flight assignments.')
            desired_refs = flight_rows(doc)
            flight_jobs = []
            for key, header in area_headers.items():
                rows = desired_refs.get(key, ())
                addresses, more = self.block(header, 8, 10); zone_guards.extend(more)
                current = tuple(self.process.read(a, 8) for a in addresses)
                if current != expected_rows.get(key, ()):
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
            if live_keys is not None:
                self.flight_by_identity.update((uid, next_flights[key]) for key, uid in live_keys.items())
            self.prepared = dict(values=tags.values(edit.after), area_layout=live_areas,
                volumes=[struct.unpack_from('<3h', n.raw, 38) for n in compiled['AVOIDANCE']],
                splines=[(tuple(struct.unpack_from('<f', p.raw, 28)[0] for p in n.children[('control points',)]),
                          tuple((struct.unpack_from('<h', p.raw)[0], struct.unpack_from('<3f', p.raw, 4), struct.unpack_from('<3f', p.raw, 16))
                                for p in n.children[('volume intersect points',)])) for n in compiled['SPLINE']])
            if retired:
                self.prepared['volumes'] = compact_volume_areas(self.prepared['volumes'], navigation)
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
