"""Blender-owned Reach navigation, with guarded commits and stable references.

Tag previews never write to disk. Native allocations are detached until all
floor queries, indices and reference repairs have been validated. Baselines
are retained across saves so Blender undo can restore deleted definitions.
"""
from contextlib import ExitStack, nullcontext
from copy import copy, deepcopy
from dataclasses import replace
from functools import partial
from itertools import islice
from pathlib import Path
import struct
from collections import defaultdict, deque
from math import atan2, cos, dist, hypot, isfinite, sin

from .sapien_authoring import Memory, root_layout
from .sapien_objective_tree import Layout, Node, PendingEdit, normalized
from .sapien_reference_frames import FramePublication, MAX_QUERIES, read_table, sample
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from ..tags import scenario_navigation as edits, scenario_floor_points as floors
from ..tags.scenario_floor_points import FiringPlacement
from ..tags.scenario_ai import block, value
from ..tags.scenario_markers import block_definition
from ..tags.scenario_resources import _copy_field
from ..tags import scenario_reference_frames as frames


def snapshot(document):
    definitions = frames.catalog(document)

    def identity(index):
        return definitions[index] if 0 <= index < len(definitions) else index

    def area(zone, index, row):
        model = edits.area_snapshot(zone, index)
        model['outline_reference'] = identity(model['outline_reference'])
        model['manual_reference'] = identity(model['manual_reference'])
        for vertex in model['outline_vertices']:
            vertex['reference'] = identity(vertex['reference'])
        for point in model['points'].values():
            point['reference'] = identity(point['reference'])
            # Disk saving writes the verified runtime sector into the tag.
            # Attachment status is derived, so it cannot change authorship.
            point.pop('bound')
        return dict(model, bsp=value(row, 'bsp index'))

    return [dict(name=value(z, 'name'), giants=z.field('flags').get_flag(edits.ZONE_FLAG),
                 areas=[area(z, i, a)
                        for i, a in enumerate(block(z, 'areas'))])
            for z in block(document.tag.root(), 'zones')]


def without_generation(catalog):
    return [{**zone, 'areas': [{key: value for key, value in area.items() if key != 'generation'}
                              for area in zone['areas']]} for zone in catalog]


def identities(document, revision):
    return [dict(key=f'{revision}:z:{zi}', areas=[f'{revision}:z:{zi}:a:{i}' for i in range(len(block(z, 'areas')))],
                 points=[f'{revision}:z:{zi}:p:{i}' for i in range(len(block(z, 'firing positions')))])
            for zi, z in enumerate(block(document.tag.root(), 'zones'))]


class GroundBindings:
    """Verify new ground attachments against live collision and compiled sectors."""

    def __init__(self, owner, deadline):
        self.owner = owner
        self.deadline = deadline
        self.bindings = {}
        self.table = None

    def __call__(self, document, request):
        if request not in self.bindings:
            from ..tags.backend import read_only_tags
            with read_only_tags(), ExitStack() as documents:
                lookup = floors.SurfaceLookup(document, documents)
                if isinstance(request, edits.MovingGroundPoint):
                    binding = self.moving(lookup, request)
                else:
                    binding = floors.resolve_point(lookup, request.position, request.bsp, self.cast, exact=request.exact)
                self.bindings[request] = binding
        return self.bindings[request]

    def frame_table(self):
        if self.table is None:
            self.table, _, _ = read_table(self.owner)
        return self.table

    def transform(self, frame):
        return self.transforms((frame,)).get(frame)

    def transforms(self, frames):
        owner = self.owner
        frames = tuple(dict.fromkeys(frames))
        return {frame: pose for i in range(0, len(frames), MAX_QUERIES)
                for frame, pose in sample(owner.session, owner.expected, frames[i:i + MAX_QUERIES],
                                          self.deadline, require_anchor=True).items()}

    def cast(self, origin, distance, *, reference_frames=None):
        owner = self.owner
        return floor_sector(owner.session, origin, distance, self.deadline, owner.expected,
                            reference_frames=reference_frames)

    def column(self, origin, vector, reference_frames, cancelled):
        def trace(start, ray):
            if cancelled.is_set():
                raise RuntimeError('Firing-point generation cancelled.')
            return sector_trace(self.owner.session, start, ray, self.deadline, self.owner.expected,
                                reference_frames=reference_frames)

        return floors.trace_column(trace, origin, vector)

    def nearby(self, position, *, reference_frames):
        x, y, z = position
        return self.cast((x, y, z + .2), .55, reference_frames=reference_frames)

    @staticmethod
    def near(position, hit, transform=None):
        x, y, z = position
        hx, hy, hz = transform.point(hit.position, to_world=True) if transform else hit.position
        return all(map(isfinite, (hx, hy, hz))) and hypot(hx-x, hy-y) <= .02 and -.36 <= hz-z <= .21

    def frame_slot(self, frame):
        table = self.frame_table()
        slots = [i for i, other in enumerate(table) if frame.same_node(other)]
        if len(slots) == 1 and table[slots[0]] == frame:
            return slots[0]

    def moving(self, lookup, request):
        slot = self.frame_slot(request.frame)
        if slot is None:
            return None
        anchor = self.transform(request.frame)
        if anchor is None:
            return None
        position = anchor.point(request.position, to_world=True)
        if request.exact:
            reach = floors.attachment_reach(position)
            x, y, z = position
            hit = self.cast((x, y, z + reach), 2 * reach, reference_frames={slot})
            matched = hit is not None and dist(position, anchor.point(hit.position, to_world=True)) <= reach
        else:
            hit = self.nearby(position, reference_frames={slot})
            matched = hit is not None and self.near(position, hit, anchor)
        if not matched or not lookup.check_moving(hit, request.frame):
            return None
        # The collision BSP belongs to the model surface. Its cluster table
        # cannot supply a missing world cluster for a newly attached point.
        cluster = request.previous_cluster if hit.cluster < 0 and hit.bsp == request.previous_bsp else hit.cluster
        return hit.bsp, hit.sector, cluster

    def placement(self, document, position, heading, *, world_bsp=None):
        """Find the native surface nearest a viewport hit or the 3D cursor."""
        table = self.frame_table()
        slots = set(range(len(table)))
        if world_bsp is not None:
            slots.add(-1)
        hit = self.nearby(position, reference_frames=slots)
        if hit is None:
            return None
        from ..tags.backend import read_only_tags
        with read_only_tags(), ExitStack() as documents:
            lookup = floors.SurfaceLookup(document, documents)
            if hit.reference_frame == -1:
                if self.near(position, hit) and lookup.check(hit, world_bsp):
                    return FiringPlacement(hit.position, hit.normal, heading)
                return None
            frame = table[hit.reference_frame]
            if sum(frame.same_node(other) for other in table) != 1 or not lookup.check_moving(hit, frame):
                return None
            anchor = self.transform(frame)
            if anchor is None or not self.near(position, hit, anchor):
                return None
            return self.moving_placement(hit, heading, frame, anchor)

    @staticmethod
    def moving_placement(hit, heading, frame, anchor):
        normal = anchor.direction(hit.normal, to_world=False)
        x, y, _ = anchor.direction((cos(heading), sin(heading), 0.), to_world=False)
        return FiringPlacement(hit.position, normal, atan2(y, x), frame, anchor)

    @staticmethod
    def check_grid_pose(current, anchor):
        if (current is None or dist(current.origin, anchor.origin) > .005
                or abs(current.scale - anchor.scale) > .0005
                or any(dist(a, b) > .001 for a, b in zip(current.axes, anchor.axes))):
            raise ValueError('An outline reference frame moved during generation. Retry when it is stationary.')

    def cover_points(self, lookup, outline, bottom, top, bsp, heading, retained, cancelled, settings, active_bsps,
                     anchors, *, local=False):
        """Project the compiled edges, then classify the usable firing positions."""
        polygon = tuple((x, y) for x, y, _ in outline)
        owner = self.owner
        candidates = {}
        clearance = max(.5, settings.clearance)
        length = floors.COVER_CAST_ABOVE + floors.COVER_CAST_BELOW
        for frame, anchor in anchors.items():
            slot = self.frame_slot(frame) if frame is not None else -1
            if slot is None:
                raise ValueError('An outline reference frame changed during generation.')
            to_area = partial(anchor.point, to_world=True) if anchor is not None and not local else None
            ray = anchor.direction((0., 0., -length * anchor.scale), to_world=True) if anchor else (0., 0., -length)
            samples = {}
            for edge_bsp, sectors, position in lookup.cover_samples(
                    outline, bottom, top, settings, bsp, active_bsps, frame=frame, to_area=to_area):
                samples.setdefault(position, set()).update((edge_bsp, sector) for sector in sectors)
            # A model's navigation can be compiled into several structure
            # BSPs. Let one collision prove which copy is currently in use.
            for position, attachments in samples.items():
                if cancelled.is_set():
                    raise RuntimeError('Firing-point generation cancelled.')
                local_origin = position[0], position[1], position[2] + floors.COVER_CAST_ABOVE
                origin = anchor.point(local_origin, to_world=True) if anchor else local_origin
                hit = sector_ray(owner.session, origin, ray, self.deadline, owner.expected, reference_frames={slot})
                if hit is None or (hit.bsp, hit.sector) not in attachments:
                    continue
                valid = lookup.check_moving(hit, frame) if frame is not None else lookup.check(hit, bsp)
                xyz = to_area(hit.position) if to_area else hit.position
                x, y, z = xyz
                if (not valid or not bottom - .0001 <= z <= top + .0001 or not floors.inside(x, y, polygon)
                        or not floors.has_clearance(xyz, retained, clearance)):
                    continue
                placement = (self.moving_placement(hit, heading, frame, anchor) if to_area else
                             FiringPlacement(hit.position, anchor.direction(hit.normal, to_world=False) if anchor else hit.normal,
                                             heading, frame, anchor))
                candidates.setdefault((frame, hit.position), (xyz, placement, hit))
        result = []
        accepted = []
        for batch in cover_probes(owner.session, owner.expected, candidates.values(), self.deadline, active_bsps, cancelled):
            for (xyz, placement, hit), (distances, lean) in batch:
                flags = cover_flags(distances, lean, settings.offset, mobile=hit.reference_frame >= 0)
                if flags is not None and floors.has_clearance(xyz, accepted, clearance):
                    accepted.append(xyz)
                    result.append(replace(placement, flags=flags, cover_edge=True))
                    floors.check_point_count(result)
        return result, accepted

    def classify_grid(self, candidates, active_bsps, cancelled):
        """Classify each verified floor hit, including separate layers in a column."""
        owner = self.owner
        for batch in cover_probes(owner.session, owner.expected, candidates, self.deadline, active_bsps, cancelled):
            for (_, placement, hit), (distances, lean) in batch:
                flags = cover_flags(distances, lean, mobile=hit.reference_frame >= 0)
                yield replace(placement, flags=flags)

    def mixed_grid(self, document, vertices, retained, bsp, heading, lattice, cancelled, *,
                   layered=False, clearance=0., cover=None, classify=False, active_bsps=0):
        """Project the mixed outline to world XY, then bind each hit independently."""
        from ..tags.backend import read_only_tags
        outline_frames = tuple(dict.fromkeys(frame for _, frame in vertices if frame is not None))
        anchors = self.transforms(outline_frames)
        if len(anchors) != len(outline_frames):
            raise ValueError('Load all of the outline’s reference frames in Sapien before generating points.')

        def world(entry):
            position, frame = entry
            return anchors[frame].point(position, to_world=True) if frame is not None else position

        outline = tuple(map(world, vertices))
        edits.validate_outline('AI area', (), outline)
        retained = tuple(map(world, retained))
        samples, bottom, top = lattice(outline, retained)
        slots = {slot: frame for frame in anchors if (slot := self.frame_slot(frame)) is not None}
        allowed = {-1, *slots}
        results = []
        grid = []
        with read_only_tags(), ExitStack() as documents:
            lookup = floors.SurfaceLookup(document, documents)
            cover_positions = ()
            if cover:
                results, cover_positions = self.cover_points(lookup, outline, bottom, top, bsp, heading, retained,
                                                             cancelled, cover, active_bsps, {None: None, **anchors})
            for x, y in samples:
                if cancelled.is_set():
                    raise RuntimeError('Firing-point generation cancelled.')
                origin = x, y, top
                hits = (self.column(origin, (0., 0., bottom - top), allowed, cancelled) if layered
                        else (self.cast(origin, top - bottom, reference_frames=allowed),))
                for hit in hits:
                    if hit is None:
                        continue
                    frame = slots.get(hit.reference_frame)
                    anchor = anchors.get(frame)
                    world_position = anchor.point(hit.position, to_world=True) if anchor else hit.position
                    hx, hy, hz = world_position
                    if (not all(map(isfinite, world_position)) or hypot(hx - x, hy - y) > .005
                            or not bottom - .005 <= hz <= top + .005
                            or not floors.has_clearance(world_position, retained, clearance)
                            or cover and not floors.has_clearance(world_position, cover_positions, max(.5, cover.clearance))):
                        continue
                    if frame is not None and lookup.check_moving(hit, frame):
                        placement = self.moving_placement(hit, heading, frame, anchor)
                    elif hit.reference_frame == -1 and lookup.check(hit, bsp):
                        placement = FiringPlacement(hit.position, hit.normal, heading)
                    else:
                        continue
                    grid.append((world_position, placement, hit))
                    floors.check_point_count(grid, already_accepted=len(results))
        results.extend(self.classify_grid(grid, active_bsps, cancelled) if classify else
                       (p for _, p, _ in grid))
        current = self.transforms(anchors)
        for frame, anchor in anchors.items():
            self.check_grid_pose(current.get(frame), anchor)
        return tuple(results)

    def grid(self, document, frame, samples, bottom, top, heading, cancelled, *, layered=False, retained=(), clearance=0.,
             cover=None, outline=(), classify=False, active_bsps=0):
        """Cast in one moving outline's local grid and keep only its own floor."""
        from ..tags.backend import read_only_tags
        slot = self.frame_slot(frame)
        anchor = self.transform(frame) if slot is not None else None
        if anchor is None:
            raise ValueError('Load the outline’s walkable reference frame in Sapien before generating points.')
        ray = anchor.direction((0., 0., (bottom - top) * anchor.scale), to_world=True)
        hits = []
        grid = []
        with read_only_tags(), ExitStack() as documents:
            lookup = floors.SurfaceLookup(document, documents)
            cover_positions = ()
            if cover:
                hits, cover_positions = self.cover_points(lookup, outline, bottom, top, -1, heading, retained, cancelled,
                                                          cover, active_bsps, {frame: anchor}, local=True)
            for x, y in samples:
                if cancelled.is_set():
                    raise RuntimeError('Firing-point generation cancelled.')
                origin = anchor.point((x, y, top), to_world=True)
                candidates = (self.column(origin, ray, {slot}, cancelled) if layered else
                              (sector_ray(self.owner.session, origin, ray, self.deadline, self.owner.expected,
                                          reference_frames={slot}),))
                for hit in candidates:
                    if hit is None or not lookup.check_moving(hit, frame):
                        continue
                    hx, hy, hz = hit.position
                    if (hypot(hx-x, hy-y) <= .005 and bottom - .005 <= hz <= top + .005
                            and floors.has_clearance(hit.position, retained, clearance)
                            and (not cover or floors.has_clearance(hit.position, cover_positions, max(.5, cover.clearance)))):
                        normal = anchor.direction(hit.normal, to_world=False)
                        placement = FiringPlacement(hit.position, normal, heading, frame, anchor)
                        grid.append((hit.position, placement, hit))
                        floors.check_point_count(grid, already_accepted=len(hits))
        hits.extend(self.classify_grid(grid, active_bsps, cancelled) if classify else
                    (p for _, p, _ in grid))
        self.check_grid_pose(self.transform(frame), anchor)
        return tuple(hits)


def slots_for(base, changes, revision):
    result = deepcopy(base)
    for key, change in sorted(changes.items(), key=lambda kv: tuple(map(int, kv[0].split(':')))):
        if 'create' not in change: continue
        indices = tuple(map(int, key.split(':')))
        zi = indices[0]
        if len(indices) == 1:
            if zi != len(result): raise PendingEdit('Invalid live zone identity')
            result.append(dict(key=f'{revision}:z:{zi}', areas=[], points=[]))
        else:
            if indices[1] != len(result[zi]['areas']): raise PendingEdit('Invalid live area identity')
            result[zi]['areas'].append(f'{revision}:z:{zi}:a:{indices[1]}')
    return result


def compact_ids(slots, saved):
    result = []
    for zi, entry in enumerate(slots):
        if saved.zone_indices.get(zi, zi) < 0: continue
        row = deepcopy(entry)
        row['areas'] = [k for ai, k in enumerate(row['areas']) if saved.area_indices.get(zi, {}).get(ai, ai) >= 0]
        mapping = saved.point_indices.get(zi)
        if mapping is not None:
            row['points'] = [entry['points'][int(k)] if not edits.NEW_POINT(k) else k
                             for k, _ in sorted(mapping.items(), key=lambda kv: int(kv[1]))]
        result.append(row)
    return result


def overlay(layout, original, before, after, definition):
    """Merge authored tag differences over the loaded native hidden fields."""
    node = deepcopy(original) if original is not None else tree.from_tag(layout, after, definition)
    for path, at, size, spec in tree.fields(layout, definition):
        if spec['type'] == 'block': continue
        if before is None or before.raw[at:at+size] != after.raw[at:at+size]:
            node.raw[at:at+size] = after.raw[at:at+size]
    return node


def point_signature(point):
    # Cluster/BSP/sector are derived. All authored point values remain owned.
    return bytes(point.raw[:22])+bytes(point.raw[28:])


def point_order(before, keys, after, *, signature=point_signature, fallback=None):
    """Sapien's AI reset sorts firing rows, including within the same area."""
    pending = defaultdict(deque)
    for point, key in zip(before, keys): pending[signature(point)].append(key)
    result = []
    unmatched = []
    for index, point in enumerate(after):
        matches = pending[signature(point)]
        if matches:
            result.append(matches.popleft())
        elif fallback is not None:
            unmatched.append(index)
            result.append(None)
        else:
            raise ValueError('Sapien changed an authored firing point outside Blender; reload Live View')
    if unmatched:
        remaining = defaultdict(deque)
        for point in before:
            matches = pending[signature(point)]
            if matches:
                remaining[fallback(point)].append(matches.popleft())
        for index in unmatched:
            matches = remaining[fallback(after[index])]
            if not matches:
                raise ValueError('Sapien changed an authored firing point outside Blender; reload Live View')
            result[index] = matches.popleft()
        pending = remaining
    if any(pending.values()): raise ValueError('Sapien changed the firing-point count outside Blender; reload Live View')
    return result


class Navigation(Memory):
    def __init__(self, session, tags_root, source, objectives):
        super().__init__(session)
        native.require_ready(self.process)
        if Path(source).as_posix().removesuffix('.scenario').casefold() != self.expected[1][0].replace('\\', '/').casefold():
            raise ValueError('Navigation belongs to another scenario')
        from ..tags.scenario import ScenarioDocument
        from ..tags.backend import read_only_tags
        with read_only_tags():
            self.document = ScenarioDocument(Path(tags_root)/source, tags_root=tags_root, game='reach', must_exist=True)
        self.source, self.layout, self.objectives = source, Layout(), objectives
        self.source_revision = edits.revision(self.document)
        self.live_ids = identities(self.document, self.source_revision)
        self.file_ids = deepcopy(self.live_ids)
        self.spaces = {self.source_revision: deepcopy(self.live_ids)}
        self.baselines = {}
        self.accepted = {}
        self.current_snapshot = snapshot(self.document)
        self.frame_table, _, _ = read_table(self)
        self.validation_document = self.document
        self.attachments = {}
        self.squad_targets = {}
        self.catalogs = {}
        self.link_templates = {}
        self.external = {}
        self.known_points = {}
        loaded = [tree.from_tag(self.layout, z, 'zone_block') for z in block(self.document.tag.root(), 'zones')]
        self.capture(expected=loaded)
        self.add_baseline(self.source_revision, self.document)
        # Reuse the bounded native allocator, with no AI-specific preparation.
        self.staging = object.__new__(tree.Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        objectives.navigation = self
        objectives.navigation_source = self.source_revision
        self.catalog(self.document, self.live_ids)
        self.project_objectives(deepcopy(objectives.tree.native), objectives.accepted, capture=True)
        self.capture_external()

    def capture_external(self, *, replace_definition=None):
        """Preserve generated avoidance/cue selectors through index compaction.

        These records have integer area fields, not schema block indices. Their
        semantic targets survive deletion so undo restores the original link.
        Runtime-generated actual cues belong to Sapien's AI reset instead.
        """
        if replace_definition:
            self.external = {at: ref for at, ref in self.external.items() if ref.get('definition') != replace_definition}
        cache = {}
        definitions = {'user_hint_volume_avoidance_struct', 'combat_cue_payload_block_struct'}
        def relevant(definition):
            if definition in cache: return cache[definition]
            cache[definition] = definition in definitions
            for spec in self.layout.schema['structs'][definition]['fields']:
                if spec['type'] == 'block' and relevant(self.layout.child(spec)): cache[definition] = True
                elif spec['type'] == 'struct' and relevant(spec['definition']): cache[definition] = True
            return cache[definition]
        def walk(address, definition, guards):
            if definition in definitions:
                offsets = {name: at for name, at, _, _ in self.layout.fields(definition)}
                if definition == 'user_hint_volume_avoidance_struct':
                    at = address+offsets['zone_index']; raw = self.process.read(at, 4)
                    zi, ai = struct.unpack('<hh', raw)
                    zone = self.live_ids[zi] if 0 <= zi < len(self.live_ids) else None
                    target = (zone['key'], zone['areas'][ai]) if zone and 0 <= ai < len(zone['areas']) else None
                else:
                    at = address+offsets['area']; raw = self.process.read(at, 2); target = None
                if not replace_definition or definition == replace_definition or at not in self.external:
                    self.external[at] = dict(raw=raw, original=raw, guards=guards, target=target, definition=definition)
            for _, offset, _, spec in self.layout.fields(definition):
                if spec['type'] == 'block' and relevant(self.layout.child(spec)):
                    child = self.layout.child(spec)
                    rows, more = self.block(address+offset, self.layout.schema['structs'][child]['size'], 65536)
                    for at in rows: walk(at, child, guards+more)
                elif spec['type'] == 'struct' and relevant(spec['definition']): walk(address+offset, spec['definition'], guards)
        definition = self.layout.schema['blocks'][self.layout.schema['block']]['struct']
        for name, offset, _, spec in self.layout.fields(definition):
            if spec['type'] != 'block' or name in {'zones', 'squads', 'ai objectives', 'actual cues'}: continue
            child = self.layout.child(spec)
            if not relevant(child): continue
            rows, guards = self.block(self.root+offset, self.layout.schema['structs'][child]['size'], 65536)
            for at in rows: walk(at, child, guards)

    def capture(self, expected=None):
        rows, guards = self.block(self.root+0x3a4, 64, 128)
        self.nodes = [tree.read(self, at, 'zone_block', guards) for at in rows]
        self.guards = list(dict(guards).items())
        if expected is not None:
            if len(expected) != len(self.nodes): raise ValueError('Sapien changed the zone count outside Blender')
            for old, new, identity in zip(expected, self.nodes, self.live_ids):
                identity['points'] = point_order(old.children[('firing positions',)], identity['points'],
                                                  new.children[('firing positions',)])
        self.known_points.update({key: deepcopy(p) for z, n in zip(self.live_ids, self.nodes)
                                  for key, p in zip(z['points'], n.children[('firing positions',)])})

    def refresh(self):
        """AI resets refresh derived navigation fields, never authored values."""
        def authored(node):
            raw = bytearray(node.raw)
            for path, at, size, spec in tree.fields(self.layout, node.definition):
                if spec['type'] == 'block': raw[at:at+12] = bytes(12)
            if node.definition == 'zone_block': raw[34:36] = bytes(2)
            elif node.definition == 'areas_block_struct':
                raw[36:60] = bytes(24);raw[62:96] = bytes(34)
                struct.pack_into('<I', raw, 32, struct.unpack_from('<I', raw, 32)[0] & ~16)
            elif node.definition == 'firing_positions_block': raw[22:28] = bytes(6)
            children = {k: [authored(c) for c in rows] for k, rows in node.children.items()}
            if ('firing positions',) in children: children[('firing positions',)].sort(key=lambda row: row[0])
            return bytes(raw), children
        previous = [authored(n) for n in self.nodes]
        self.capture(expected=self.nodes)
        current = [authored(n) for n in self.nodes]
        if previous != current:
            def detail(a, b, path='zones'):
                if len(a) != len(b): return f'{path} count'
                for i, (x, y) in enumerate(zip(a, b)):
                    if x[0] != y[0]:
                        at = next(j for j, (c, d) in enumerate(zip(x[0], y[0])) if c != d)
                        return f'{path}[{i}]'
                    for key in x[1]:
                        if x[1][key] != y[1][key]: return detail(x[1][key], y[1][key], f'{path}[{i}]/{key}')
                return path
            raise ValueError('Sapien navigation changed outside Blender; reload Live View ('+detail(previous,current)+')')

    def catalog(self, document, ids):
        self.catalogs[tuple(value(z, 'name') for z in block(document.tag.root(), 'zones'))] = [r['key'] for r in ids]

    def add_baseline(self, revision, document):
        aligned=[]
        for file_ids in self.file_ids:
            index=next(i for i,z in enumerate(self.live_ids) if z['key']==file_ids['key'])
            native_ids=self.live_ids[index];node=deepcopy(self.nodes[index]);aligned.append(node)
            areas=dict(zip(native_ids['areas'],node.children[('areas',)]))
            node.children[('areas',)]=[areas[k] for k in file_ids['areas']]
            points = dict(zip(native_ids['points'], node.children[('firing positions',)]))
            node.children[('firing positions',)] = [points[k] for k in file_ids['points']]
        self.baselines[revision] = (document.tag.write_to_bytes(), aligned, deepcopy(self.file_ids))
        self.spaces[revision] = deepcopy(self.file_ids)

    def baseline(self, revision):
        if revision not in self.baselines:
            from ..tags.backend import read_only_tags
            from ..tags.scenario import ScenarioDocument
            with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root,
                                                     game='reach', must_exist=True) as doc:
                if edits.revision(doc) != revision or snapshot(doc) != self.current_snapshot:
                    raise PendingEdit('Navigation baseline changed outside Blender; reload Live View')
                self.refresh()
                self.add_baseline(revision, doc)
                self.catalog(doc, self.file_ids)
        data, nodes, ids = self.baselines[revision]
        doc = copy(self.document)
        doc._tag = doc.api.TagFile.read_from_bytes(data)
        return doc, nodes, ids

    def zone(self, index, source=None, ids=None):
        slots = self.spaces[source or self.source_revision]
        key = slots[index]['key'] if 0 <= index < len(slots) else None
        return next((i for i, z in enumerate(self.live_ids if ids is None else ids) if z['key'] == key and z.get('active',True)), -1)

    def area(self, zi, ai, source=None, ids=None):
        slots = self.spaces[source or self.source_revision]
        target = self.live_ids if ids is None else ids
        zone = self.zone(zi, source, target)
        if zone < 0: return -1, -1
        if ai < 0: return zone, -1
        key = slots[zi]['areas'][ai] if ai < len(slots[zi]['areas']) else None
        area = next((i for i, k in enumerate(target[zone]['areas']) if k == key and k in target[zone].get('active_areas',target[zone]['areas'])), -1)
        return (zone, area) if area >= 0 else (-1, -1)

    def squad_zone(self, key, index, names, ids=None):
        signature = index, tuple(names)
        previous = self.squad_targets.get(key)
        if previous is None or previous[0] != signature:
            source = self.catalogs.get(tuple(names))
            if source is None:
                if index < 0: target = None
                else: raise PendingEdit('Sync the squad’s zone catalog before changing its initial zone')
            else: target = source[index] if 0 <= index < len(source) else None
            previous = self.squad_targets[key] = signature, target
        return next((i for i, z in enumerate(self.live_ids if ids is None else ids) if z['key'] == previous[1] and z.get('active',True)), -1)

    def validation_zones(self, document):
        _copy_field(self.validation_document.tag.root().field('zones'), document.tag.root().field('zones'))

    def project_objectives(self, nodes, desired, *, source=None, ids=None, capture=False, mapping=None, templates=None):
        """Filter removed links while retaining their authored target for undo."""
        from ..tags.scenario_objective_structure import maps
        from ..tags.scenario_objective_edits import options
        source = source or self.objectives.navigation_source
        slots=getattr(getattr(self.objectives,'tree',None),'slots',None)
        om, tm = (slots.maps(desired) if slots else maps(desired)) if mapping is None else mapping
        templates = self.link_templates if templates is None else templates
        for oi, obj in enumerate(desired):
            if om[oi] < 0: continue
            node = nodes[om[oi]]
            struct.pack_into('<h', node.raw, 18, self.zone(obj['settings']['zone'], source, ids))
            for ti, entry in enumerate(obj['tasks']):
                if tm[oi][ti] < 0: continue
                task = node.children['tasks'][tm[oi][ti]]
                links = []
                for i, link in enumerate(entry['areas']):
                    space=self.spaces[source]
                    target=space[link['zone']] if 0<=link['zone']<len(space) else None
                    area_key=target['areas'][link['area']] if target and 0<=link['area']<len(target['areas']) else None
                    template=(om[oi],tm[oi][ti],target['key'] if target else None,area_key)
                    if capture and i<len(task.children['areas']):templates[template]=deepcopy(task.children['areas'][i])
                    zi, ai = self.area(link['zone'], link['area'], source, ids)
                    if zi < 0: continue
                    child = deepcopy(templates.get(template, Node('zone_set_block_struct', bytearray(28))))
                    struct.pack_into('<h', child.raw, 0, options('area type', area=True).index(link['role']))
                    child.raw[2] = (child.raw[2] & ~1) | int(link['goal'])
                    struct.pack_into('<hh', child.raw, 4, zi, ai)
                    child.raw[12:28] = bytes(16)
                    links.append(child)
                task.children['areas'] = links
                struct.pack_into('<H', task.raw, 58, struct.unpack_from('<H', task.raw, 58)[0] & ~1)
        return nodes

    def objective_snapshot(self, desired, source=None):
        result = normalized(desired)
        for obj in result:
            obj['settings']['zone'] = self.zone(obj['settings']['zone'], source,self.file_ids)
            for task in obj['tasks']:
                links = []
                for link in task['areas']:
                    zi, ai = self.area(link['zone'], link['area'], source,self.file_ids)
                    if zi >= 0: links.append(dict(link, index=len(links), zone=zi, area=ai))
                task['areas'] = links
        return result

    def build(self, document, original, before, base_ids, ids, frame_slots=()):
        """Preserve native hidden rows through point and area compaction."""
        def remap_frame(node, row, field, offset):
            if frame_slots:
                index = value(row, field)
                if 0 <= index < len(frame_slots):
                    struct.pack_into('<h', node.raw, offset, frame_slots[index])

        originals = {}; tags = {}
        # The flying-route writer owns these children after binding. A
        # navigation edit must carry its latest links forward by area identity.
        live_flights = {}
        if 'air_hints' in getattr(self.session, 'sapien_authoring_state', {}):
            live_flights = {key: area.children[('flight_hints',)] for identity, zone in zip(self.live_ids, self.nodes)
                            for key, area in zip(identity['areas'], zone.children[('areas',)])}
        for z, n, row in zip(base_ids, original, block(before.tag.root(), 'zones')):
            originals[z['key']] = n; tags[z['key']] = row
            for name, keys in (('areas', z['areas']), ('firing positions', z['points'])):
                for key, child, tag in zip(keys, n.children[(name,)], block(row, name)):
                    originals[key] = child; tags[key] = tag
        result = []
        for zi, (identity, row) in enumerate(zip(ids, block(document.tag.root(), 'zones'))):
            key = identity['key']
            node = overlay(self.layout, originals.get(key), tags.get(key), row, 'zone_block')
            for name, keys, definition in (('areas', identity['areas'], 'areas_block_struct'),
                                            ('firing positions', identity['points'], 'firing_positions_block')):
                children = []
                for key, tag in zip(keys, block(row, name)):
                    old = tags.get(key)
                    child = overlay(self.layout, originals.get(key), old, tag, definition)
                    if name == 'firing positions':
                        struct.pack_into('<h', child.raw, 20, value(tag, 'area'))
                        remap_frame(child, tag, 'reference frame', 12)
                    if name == 'areas':
                        if key in live_flights:
                            child.children[('flight_hints',)] = deepcopy(live_flights[key])
                        remap_frame(child, tag, 'manual reference frame', 60)
                        # Outline vertices can change count. Preserve all hidden
                        # fields for untouched outlines and flight hints.
                        from ..tags.scenario_resources import _fingerprint
                        if old is None or _fingerprint(old.field('points')) != _fingerprint(tag.field('points')):
                            vertices = block(tag, 'points')
                            points = [tree.from_tag(self.layout, p, 'area_sector_point_block') for p in vertices]
                            for point, vertex in zip(points, vertices):
                                remap_frame(point, vertex, 'reference frame', 12)
                            child.children[('points',)] = points
                    children.append(child)
                node.children[(name,)] = children
            result.append(node)
        return result

    def frame_projection(self, document, created=()):
        desired = frames.catalog(document)
        if not desired:
            return None
        return FramePublication(self, desired, may_add={desired[i] for i in created}, known=self.frame_table)

    def validate_vertex_outlines(self, document, saved, deadline):
        pending = [key for key in edits.shape_changes(saved.changes) if 'outline_vertices' in saved.changes[key]]
        if not pending:
            return
        from ..tags.scenario_navigation_structure import remap_key
        definitions = frames.catalog(document)
        zones = block(document.tag.root(), 'zones')
        for key in pending:
            zi, ai = map(int, remap_key(key, saved.zone_indices, saved.area_indices).split(':'))
            area = block(zones[zi], 'areas')[ai]
            vertices = edits.outline_rows_snapshot(block(area, 'points'))
            indices = {v['reference'] for v in vertices if v['reference'] >= 0}
            if not any(v['reference'] == -1 for v in vertices) and len(indices) < 2:
                continue
            if not indices:
                continue
            anchors = [definitions[i] for i in sorted(indices)]
            resolved = {}
            for first in range(0, len(anchors), MAX_QUERIES):
                resolved.update(sample(self.session, self.expected, anchors[first:first+MAX_QUERIES], deadline))
            if any(anchor not in resolved for anchor in anchors):
                raise PendingEdit('Load all anchors before syncing the mixed AI area outline.')
            world = [resolved[definitions[v['reference']]].point(v['position'], to_world=True) if v['reference'] >= 0
                     else v['position'] for v in vertices]
            try:
                edits.validate_outline(value(area, 'name'), (), world)
            except ValueError as exc:
                raise PendingEdit(str(exc)) from exc

    def attach(self, document, nodes, ids, client, deadline, ground_bindings, exact_points=()):
        """Update derived bindings only for changed points."""
        from ..tags.backend import read_only_tags
        from ..tags.scenario_pathfinding import bsp_stamps, check_bsps
        # Restoring an unchanged shipped point must preserve its original
        # attachment, including legacy/off-screen points that cannot be cast
        # against the active BSP. New/moved points still require validation.
        current = self.known_points
        stamps = bsp_stamps(document, document.tags_root)
        pending_air = []
        def cast(origin, distance):
            return self.floor(origin, distance, deadline)
        with read_only_tags(), ExitStack() as documents:
            lookup = floors.SurfaceLookup(document, documents)
            for identity, zone in zip(ids, nodes):
                areas = zone.children[('areas',)]
                for key, point in zip(identity['points'], zone.children[('firing positions',)]):
                    raw = point.raw; previous = current.get(key)
                    area = struct.unpack_from('<h', raw, 20)[0]
                    if not 0 <= area < len(areas): continue
                    if struct.unpack_from('<h', raw, 12)[0] != -1: continue
                    flags = struct.unpack_from('<H', raw, 16)[0]
                    ground = bool(flags & 64)
                    changed = (previous is None or previous.raw[:14] != raw[:14]
                               or (struct.unpack_from('<H', previous.raw, 16)[0] & 64) != (64 if ground else 0))
                    if not changed:
                        raw[14:16] = previous.raw[14:16]
                        raw[22:28] = previous.raw[22:28]
                        continue
                    bsp = struct.unpack_from('<h', areas[area].raw, 62)[0]
                    position = struct.unpack_from('<3f', raw)
                    if not ground:
                        if flags & 0x100:
                            if struct.unpack_from('<h', raw, 22)[0] < 0:
                                pending_air.append((position, bsp, raw))
                        else:
                            struct.pack_into('<hhh', raw, 22, -1, -1, -1)
                        continue
                    request = edits.WorldGroundPoint(position, bsp, exact=key in exact_points)
                    cache = stamps, request
                    binding = ground_bindings.get(request) or self.attachments.get(cache)
                    if binding is None:
                        binding = floors.resolve_point(lookup, position, bsp, cast, exact=request.exact)
                        if binding is not None: self.attachments[cache] = binding
                    if binding is None:
                        raise PendingEdit('A ground firing point has no matching walkable surface in the loaded BSP; move it onto the floor')
                    bsp, sector, cluster = binding
                    struct.pack_into('<h', raw, 14, bsp)
                    struct.pack_into('<hhh', raw, 22, cluster, bsp, sector)
        if pending_air:
            locations = airborne_locations(self.session, self.expected, (p for p, _, _ in pending_air), deadline)
            for position, bsp, raw in pending_air:
                binding = floors.air_binding(locations, position, bsp)
                if binding is None:
                    raise PendingEdit('Move the airborne firing point into open space in the area’s loaded BSP')
                struct.pack_into('<h', raw, 14, binding[0])
                struct.pack_into('<hhh', raw, 22, binding[2], -1, -1)
        for zone in nodes:
            self.metrics(zone)
        check_bsps(stamps)

    def floor(self, origin, distance, deadline):
        return floor_sector(self.session, origin, distance, deadline, self.expected)

    def generation_nodes(self, document, ids, desired):
        nodes = deepcopy(self.nodes)
        fields = [(at, size) for name, at, size, _ in self.layout.fields('areas_block_struct')
                  if name in edits.GENERATION_FIELDS]
        native_zones = {zone['key']: i for i, zone in enumerate(self.live_ids)}
        for zone, identity, before, after in zip(block(document.tag.root(), 'zones'), ids, self.current_snapshot, desired):
            zi = native_zones[identity['key']]
            live_areas = self.live_ids[zi]['areas']
            targets = nodes[zi].children[('areas',)]
            for row, key, old, new in zip(block(zone, 'areas'), identity['areas'], before['areas'], after['areas']):
                if old['generation'] == new['generation']:
                    continue
                raw = row.raw
                target = targets[live_areas.index(key)].raw
                for at, size in fields:
                    target[at:at + size] = raw[at:at + size]
        return nodes

    @staticmethod
    def metrics(zone):
        """Derived world-space area ranges, means, occupancy and zone BSP mask."""
        from math import sqrt, dist
        mask = 0
        points = zone.children[('firing positions',)]
        for ai, area in enumerate(zone.children[('areas',)]):
            rows = [(i, p.raw) for i, p in enumerate(points) if struct.unpack_from('<h', p.raw, 20)[0] == ai]
            if rows and rows[-1][0] - rows[0][0] + 1 != len(rows): raise PendingEdit('Noncontiguous firing-point area')
            struct.pack_into('<hh', area.raw, 56, rows[0][0] if rows else -1, len(rows))
            if struct.unpack_from('<h', area.raw, 60)[0] != -1: continue
            positions = [struct.unpack_from('<3f', raw) for _, raw in rows if struct.unpack_from('<h', raw, 12)[0] == -1]
            if positions:
                mean = tuple(sum(p[i] for p in positions)/len(positions) for i in range(3))
                struct.pack_into('<3fhhf', area.raw, 36, *mean, -1, struct.unpack_from('<h', area.raw, 62)[0],
                                 sqrt(sum(dist(p, mean)**2 for p in positions)/len(positions)))
            area.raw[64:96] = bytes(32)
            for _, raw in rows:
                cluster, bsp = struct.unpack_from('<hh', raw, 22)
                if bsp < 0 and cluster >= 0 and not struct.unpack_from('<H', raw, 16)[0] & 64:
                    bsp = struct.unpack_from('<h', raw, 14)[0]
                if 0 <= bsp < 16:
                    mask |= 1 << bsp
                    if 0 <= cluster < 256:
                        word, bit = divmod(cluster, 32)
                        offset = 64+word*4
                        struct.pack_into('<I', area.raw, offset, struct.unpack_from('<I', area.raw, offset)[0] | (1 << bit))
            if area.children[('points',)]:
                struct.pack_into('<I', area.raw, 32, struct.unpack_from('<I', area.raw, 32)[0] & ~16)
        struct.pack_into('<H', zone.raw, 34, mask)

    def apply(self, edit, client, deadline):
        self.check()
        document, original, base_ids = self.baseline(edit.revision)
        if edit.revision == self.source_revision and edit.changes == self.accepted: return ''
        self.refresh()
        # Hint saves change the shared navigation revision, but not authored
        # zones/points. Adopt that baseline without regenerating every area's
        # derived metrics or submitting a map-sized no-op transaction.
        from ..tags.scenario_resources import _fingerprint
        if (not edit.changes and base_ids == self.file_ids
                and _fingerprint(document.tag.root().field('zones')) ==
                    _fingerprint(self.validation_document.tag.root().field('zones'))):
            self.source_revision, self.accepted = edit.revision, {}
            self.validation_document = document
            return ''
        before = copy(document); before._tag = document.api.TagFile.read_from_bytes(document.tag.write_to_bytes())
        if any(edits.frame_bindings(edit.changes)):
            # Script Points can append a saved frame without changing the navigation revision.
            from ..tags.backend import read_only_tags
            from ..tags.scenario import ScenarioDocument
            with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root,
                                                     game='reach', must_exist=True) as disk:
                known, latest = frames.catalog(document), frames.catalog(disk)
                if latest[:len(known)] == known and len(latest) > len(known):
                    _copy_field(disk.tag.root().field(frames.BLOCK), document.tag.root().field(frames.BLOCK))
        slots = slots_for(base_ids, edit.changes, edit.revision)
        self.spaces[edit.revision] = slots
        validation = copy(document); validation._tag = document.api.TagFile.read_from_bytes(document.tag.write_to_bytes())
        bind_ground = GroundBindings(self, deadline)
        try:
            edits.stage(validation, edit, edits.revision(validation), defer_compaction=True, bind_ground=bind_ground)
            saved = edits.stage(document, edit, edits.revision(document), bind_ground=bind_ground)
        except (ValueError, KeyError, IndexError) as exc: raise PendingEdit(str(exc)) from exc
        if saved:
            self.validate_vertex_outlines(document, saved, deadline)
        ids = compact_ids(slots, saved) if saved else deepcopy(base_ids)
        desired = snapshot(document)
        if (ids == self.file_ids and desired != self.current_snapshot
                and without_generation(desired) == without_generation(self.current_snapshot)):
            nodes = self.generation_nodes(document, ids, desired)
            # These inputs only affect the next explicit generation job.
            # Keep live path caches and the engine's derived area fields.
            obj = self.objectives
            self.commit(nodes, obj.tree.native, (), (), False, deadline)
            self.source_revision, self.accepted = edit.revision, deepcopy(edit.changes)
            self.validation_document, self.current_snapshot = validation, desired
            self.capture(expected=nodes)
            return 'Firing-point generation settings synced'
        frame_plan = self.frame_projection(document, saved.frame_indices.values() if saved else ())
        frame_slots = frame_plan.slots if frame_plan else ()
        if frame_slots == tuple(range(len(frame_slots))):
            frame_slots = ()
        nodes = self.build(document, original, before, base_ids, ids, frame_slots)
        file_ids = deepcopy(ids)
        exact_points = {key for change in edit.changes.values() for key, point in change.get('added', {}).items()
                        if point.get('generated')}
        self.attach(document, nodes, ids, client, deadline, bind_ground.bindings, exact_points)
        from .sapien_navigation_slots import arrange
        nodes,ids=arrange(self,nodes,ids)
        obj = self.objectives
        obj.tree.capture()
        objectives = self.project_objectives(deepcopy(obj.tree.native), obj.accepted, ids=ids)
        refs, guards = self.reference_writes(ids)
        structural = ids != self.live_ids
        with frame_plan.stage(deadline) if frame_plan else nullcontext():
            self.commit(nodes, objectives, refs, guards, structural, deadline, frame_plan)
        try:
            self.check()
            if frame_plan:
                self.frame_table = frame_plan.layout
            for address, _, raw in refs:
                if address in self.external: self.external[address]['raw'] = raw
            self.live_ids = ids
            self.file_ids = file_ids
            self.source_revision, self.accepted = edit.revision, deepcopy(edit.changes)
            self.validation_document = validation
            self.current_snapshot = desired
            self.catalog(validation, slots)
            self.catalog(document, file_ids)
            self.capture(expected=nodes)
            obj.rebind(); obj.tree.capture()
            ai = getattr(obj, 'ai', None)
            if ai is not None: ai.bind(ai.model)
        except Exception:
            self.process.sapien_sync_uncertain = True
            raise
        return 'Navigation synced; running AI preserved'

    def reference_writes(self, ids):
        writes, guards = [], []
        for address, ref in self.external.items():
            raw = ref['original']
            target = ref['target']
            if target is not None:
                zi = next((i for i, z in enumerate(ids) if z['key'] == target[0] and z.get('active',True)), -1)
                ai = next((i for i, k in enumerate(ids[zi]['areas']) if k == target[1] and k in ids[zi].get('active_areas',ids[zi]['areas'])), -1) if zi >= 0 else -1
                raw = struct.pack('<hh', zi if ai >= 0 else -1, ai)
            elif len(raw) == 2:
                first = next(iter(self.baselines))
                original = self.baselines[first][2]
                changed = any(self.area(zi, ai, first, ids) != (zi, ai)
                              for zi, zone in enumerate(original) for ai in range(len(zone['areas'])))
                if changed: raw = b'\xff\xff'
            guards.extend(ref['guards'])
            writes.append((address, ref['raw'], raw))
        ai = getattr(self.objectives, 'ai', None)
        if ai is not None:
            for identity, (address, more, fields, values) in ai.bindings.items():
                if identity[0] != 'squad': continue
                key = ai.identity_keys[identity]
                row = ai.accepted[identity]
                index = self.squad_zone(key, row['initial zone'], ai.model['zones'], ids)
                old = values['initial zone']
                after = struct.pack('<h', index)
                guards.extend(more)
                writes.append((address+40, old, after))
        return writes, list(dict(guards).items())

    def commit(self, nodes, objectives, references, reference_guards, structural, deadline, frame_plan=None):
        p = self.process; obj = self.objectives
        references = list(references)
        if frame_plan:
            if frame_plan.write:
                references.append(frame_plan.write)
            reference_guards = [*reference_guards, *frame_plan.guards]
        guards = native.pack_guards([*self.guards, *obj.tree.current_guards, *reference_guards])

        def publish(guards, writes, *, refresh=True):
            native.exchange(self.session, self.expected, guards, writes, deadline, refresh_navigation=refresh,
                            navigation_replan=refresh, frame_append=frame_plan.append if frame_plan else None)
            if frame_plan:
                frame_plan.published = True

        def same_shape(a, b):
            return (len(a) == len(b) and all(x.definition == y.definition and x.children.keys() == y.children.keys()
                and all(same_shape(x.children[k], y.children[k]) for k in x.children) for x, y in zip(a, b)))
        if not structural and same_shape(self.nodes, nodes) and same_shape(obj.tree.native, objectives):
            # Moving a marker/property does not reallocate the whole scenario
            # or erase AI. Only changed, non-header bytes cross the bridge.
            writes = list(references)
            refresh = any(before != after for _, before, after in references)

            def patches(header, old_nodes, new_nodes, tuple_paths):
                nonlocal refresh
                if not old_nodes: return
                addresses, more = self.block(header, len(old_nodes[0].raw), 65536)
                guards.extend(more)
                for address, old, new in zip(addresses, old_nodes, new_nodes):
                    for name, at, size, spec in self.layout.fields(new.definition):
                        key = (name,) if tuple_paths else name
                        if spec['type'] == 'block': patches(address+at, old.children[key], new.children[key], tuple_paths)
                        elif size and old.raw[at:at+size] != new.raw[at:at+size]:
                            if new.definition != 'areas_block_struct' or name not in edits.GENERATION_FIELDS:
                                refresh = True
                            for offset in range(at, at+size, 64):
                                end = min(offset+64, at+size)
                                writes.append((address+offset, bytes(old.raw[offset:end]), bytes(new.raw[offset:end])))
            patches(self.root+0x3a4, self.nodes, nodes, True)
            patches(self.root+0x734, obj.tree.native, objectives, False)
            if not any(before != after for _, before, after in writes):
                return
            guards = native.pack_guards(guards)
            if len(guards)+len(writes) > native.MAX_ROWS:
                raise PendingEdit('Navigation exceeds the live transaction limit; save and reload Live View')
            publish(guards, writes, refresh=refresh)
            return
        # No engine-frame access to new blocks until the single guarded swap.
        if len(guards)+len(references)+2 > native.MAX_ROWS:
            raise PendingEdit('Navigation exceeds the live transaction limit; save and reload Live View')
        layout = root_layout()
        jobs, requests = [], []
        for name, rows in (('zones', nodes), ('ai objectives', objectives)):
            offset, stride = layout[name]
            address = self.root + offset
            old = p.read(address, 12)
            jobs.append((address, old))
            requests.append((len(rows), stride, old[8:], block_definition('reach', name)['max_count']))
        arena = Arena(self, capacity=len(jobs))
        try:
            staged = arena.allocate_many(requests, deadline)
            self.staging.fill([(staged[0].slot, nodes)], deadline)
            # These links refer to the new zones, which are not visible yet.
            obj.tree.fill(staged[1].slot, objectives, deadline, connectivity=False)
            writes = [(address, old, item.header) for item, (address, old) in zip(staged, jobs)]
            publish([*guards, *arena.guards], writes + references)
            for item, (_, old) in zip(staged, jobs):
                arena.published(item, old)
        finally:
            arena.close(deadline)


def _collision_data(session,origin,vector,deadline,expected=None,*,ignore=None,objects=False):
    from math import isfinite
    if (len(origin)!=3 or len(vector)!=3 or not all(isfinite(v) and abs(v)<=100000 for v in (*origin,*vector))
            or not 1e-12<sum(v*v for v in vector)<=10000**2
            or ignore is not None and (type(ignore) is not int or not 0<=ignore<=0xffffffff)):raise ValueError('Invalid Sapien collision ray.')
    native.require_ready(session.process)
    p = session.process; slot = p.sapien_sync_callback+native.SCRATCH+0x600
    data = bytearray(0xc0)
    struct.pack_into('<3f', data, 0, *origin)
    struct.pack_into('<3f', data, 16, *vector)
    struct.pack_into('<hh', data, 44, -1, -1)
    struct.pack_into('<h', data, 64+0x28, -1)
    if ignore is not None:struct.pack_into('<I',data,48,ignore)
    struct.pack_into('<I',data,52,int(objects))
    p.write(slot, bytes(data))
    expected = expected or (session.info().connections, native.model_context(p))
    root = expected[1][2]
    packed = native.exchange(session, expected, [(root+0x3a4, p.read(root+0x3a4, 12))], [], deadline,
                             operations=[(6 if ignore is None else 39, slot, slot+16, slot+32, slot+64)])[0]
    return packed,p.read(slot,len(data))


def _world_hit(data,origin,vector):
    from math import isfinite
    from .game_view_surfaces import Hit
    raw=data[64:];kind=struct.unpack_from('<I',raw)[0]
    if kind==0:return None
    if kind not in (1,2,3,4):raise ValueError('Invalid Sapien collision result.')
    if kind==4 and struct.unpack_from('<I',raw,0x40)[0]==0xffffffff:raise ValueError('Invalid Sapien object collision identity.')
    t=struct.unpack_from('<f',raw,4)[0];position=struct.unpack_from('<3f',raw,8);normal=struct.unpack_from('<3f',raw,0x2c)
    if not isfinite(t) or not 0<=t<=1 or not all(isfinite(v) for v in (*position,*normal)):
        raise ValueError('Invalid Sapien collision position.')
    if any(abs(v-(o+d*t))>.005 for v,o,d in zip(position,origin,vector)):
        raise ValueError('Sapien collision position does not match its world ray.')
    if not .999<sum(v*v for v in normal)<1.001:raise ValueError('Invalid Sapien collision normal.')
    return Hit(position,normal)


def collision_ray(session,origin,vector,deadline,expected=None,*,ignore=0xffffffff,objects=False):
    """World geometry hit, independent of pathfinding-sector attachment."""
    packed,data=_collision_data(session,origin,vector,deadline,expected,ignore=ignore,objects=objects)
    return _world_hit(data,origin,vector)


def collision_rays(session,rays,deadline,expected=None,*,ignores=None,objects=False):
    """Bounded read-only batches; private outputs never alias the UI mailbox."""
    return [_world_hit(data, origin, vector) for _, data, origin, vector in
            _collision_samples(session, rays, deadline, expected, 39, ignores, objects)]


def sector_rays(session, rays, deadline, expected):
    """Find the native world-space sector on each ray, without moving placements."""
    return [_sector_hit(packed, data, None) for packed, data, _, _ in
            _collision_samples(session, rays, deadline, expected, 6, None, False)]


def _collision_samples(session, rays, deadline, expected, operation, ignores, objects):
    from math import isfinite
    rays=tuple(rays)
    if len(rays)>4096:raise ValueError('Use a smaller brush; at most 4,096 floor projections fit in one stroke.')
    for origin,vector in rays:
        if (len(origin)!=3 or len(vector)!=3 or not all(isfinite(v) and abs(v)<=100000 for v in (*origin,*vector))
                or not 1e-12<sum(v*v for v in vector)<=10000**2):raise ValueError('Invalid Sapien collision ray.')
    if not rays:return []
    ignores=tuple(ignores) if ignores is not None else (0xffffffff,)*len(rays)
    if len(ignores)!=len(rays) or any(type(v) is not int or not 0<=v<=0xffffffff for v in ignores):raise ValueError('Invalid ignored collision objects.')
    p=session.process;native.require_ready(p)
    expected=expected or (session.info().connections,native.model_context(p));root=expected[1][2]
    guard=root+0x3a4,p.read(root+0x3a4,12)
    active=native.exchange(session,expected,[guard],[],deadline,operations=[(19,0,0,0,0)])[0]
    address=p.k.VirtualAllocEx(p.h,None,len(rays)*0xc0,0x3000,4)
    if not address:raise OSError('Cannot allocate Sapien floor-query results.')
    try:
        payload=bytearray(len(rays)*0xc0)
        for i,(origin,vector) in enumerate(rays):
            at=i*0xc0;struct.pack_into('<3f',payload,at,*origin);struct.pack_into('<3f',payload,at+16,*vector)
            struct.pack_into('<hh',payload,at+44,-1,-1);struct.pack_into('<h',payload,at+64+0x28,-1)
            struct.pack_into('<I',payload,at+48,ignores[i])
            struct.pack_into('<I',payload,at+52,int(objects))
        p.write(address,bytes(payload))
        packed = []
        for start in range(0,len(rays),32):
            jobs=[(19,0,0,0,0)]
            for i in range(start,min(start+32,len(rays))):
                at=address+i*0xc0;jobs.append((operation,at,at+16,at+32,at+64))
            result=native.exchange(session,expected,[guard],[],deadline,operations=jobs)
            if result[0]!=active:raise ValueError('The loaded BSP set changed during floor projection. Start the stroke again.')
            packed.extend(result[1:])
        data=p.read(address,len(payload))
        if native.exchange(session,expected,[guard],[],deadline,operations=[(19,0,0,0,0)])[0]!=active:
            raise ValueError('The loaded BSP set changed during floor projection. Start the stroke again.')
        return [(reply, data[i*0xc0:(i+1)*0xc0], origin, vector)
                for i, (reply, (origin, vector)) in enumerate(zip(packed, rays, strict=True))]
    finally:
        # A late native acknowledgement can still refer to these outputs.
        # Retain them until process exit when completion is uncertain.
        if p.h and not getattr(p,'sapien_sync_uncertain',False):p.check(p.k.VirtualFreeEx(p.h,address,0,0x8000))


DECORATOR_FLOOR_WINDOW = 4096


def decorator_floor_chunk(session, rays, deadline, expected, *, context=None, cancel=None):
    """Query a private window of native editor hits, with at most one batch per frame.

    The returned context guards every subsequent window of the same stroke.
    Call on the session worker. Only acknowledged output is released.
    """
    from concurrent.futures import CancelledError
    from math import isfinite
    from .game_view_surfaces import Hit

    if not 0 < len(rays) <= DECORATOR_FLOOR_WINDOW:
        raise ValueError('Invalid decorator floor query window.')
    stride = native.DECORATOR_FLOOR_STRIDE
    payload = bytearray(len(rays) * stride)
    for i, (origin, vector) in enumerate(rays):
        if (len(origin)!=3 or len(vector)!=3 or not all(isfinite(v) and abs(v)<=100000 for v in (*origin,*vector))
                or not 1e-12 < sum(v*v for v in vector) <= 10000**2):
            raise ValueError('Invalid decorator floor ray.')
        struct.pack_into('<3f4x3f', payload, i*stride, *origin, *vector)
    if cancel is not None and cancel.is_set():
        raise CancelledError()
    p=session.process
    native.require_ready(p)
    root=expected[1][2]
    if context is None:
        guard=(root+0x3a4,p.read(root+0x3a4,12))
        active=native.exchange(session,expected,[guard],[],deadline,operations=[(19,0,0,0,0)])[0]
        context=guard,active
    guard,active=context
    address=p.k.VirtualAllocEx(p.h,None,len(payload),0x3000,4)
    if not address:raise OSError('Cannot allocate Sapien decorator floor query results.')
    try:
        p.write(address,bytes(payload))
        step=native.MAX_DECORATOR_FLOOR_RAYS
        for start in range(0,len(rays),step):
            if cancel is not None and cancel.is_set():
                raise CancelledError()
            count=min(step,len(rays)-start)
            ops=[(19,0,0,0,0),(42,address+start*stride,count,0,0)]
            current,done=native.exchange(session,expected,[guard],[],deadline,operations=ops)
            if current!=active:raise ValueError('The loaded BSP set changed during floor projection. Start the stroke again.')
            if done!=count:raise ValueError('Sapien rejected a decorator floor query batch.')
        data=p.read(address,len(payload))
        results=[]
        for i,(origin,vector) in enumerate(rays):
            at=i*stride
            found=data[at+28]
            if not found:
                results.append(None)
                continue
            kind,*values=struct.unpack_from('<I6f',data,at+32)
            position=tuple(values[:3]);normal=tuple(values[3:])
            if (found!=1 or kind not in (0,1,2) or not all(isfinite(v) for v in values)
                    or not .999 < sum(v*v for v in normal) < 1.001):
                raise ValueError('Invalid Sapien decorator floor hit.')
            length2=sum(d*d for d in vector)
            fraction=sum((p-o)*d for p,o,d in zip(position,origin,vector))/length2
            if not -.005<=fraction<=1.005 or any(abs(p-o-d*fraction)>.005 for p,o,d in zip(position,origin,vector)):
                raise ValueError('Sapien decorator floor hit is outside its requested ray.')
            results.append(Hit(position,normal))
        return results,context
    finally:
        if p.h and not getattr(p,'sapien_sync_uncertain',False):p.check(p.k.VirtualFreeEx(p.h,address,0,0x8000))


def loaded_floor_bsps(session, expected, deadline):
    at = expected[1][2] + 0x3a4
    active, = native.exchange(session, expected, [(at, session.process.read(at, 12))], [], deadline,
                              operations=[(19, 0, 0, 0, 0)])
    return active


# A detached 40-byte firing row, 20 hit bytes, 20 float distances, and flags.
COVER_QUERY_STRIDE = 144


def cover_probes(session, expected, candidates, deadline, active_bsps, cancelled):
    """Run read-only sector traces with bounded, worker-owned buffers."""
    process = session.process
    start = process.sapien_sync_callback + native.COVER_DATA
    root = expected[1][2]
    guard = root + 0x3a4, process.read(root + 0x3a4, 12)
    candidates = iter(candidates)
    while batch := tuple(islice(candidates, 16)):
        if cancelled.is_set():
            raise RuntimeError('Firing-point generation cancelled.')
        rows = bytearray(len(batch) * COVER_QUERY_STRIDE)
        jobs = [(19, 0, 0, 0, 0)]
        for index, (_, placement, hit) in enumerate(batch):
            offset = index * COVER_QUERY_STRIDE
            address = start + offset
            nx, ny, nz = placement.normal
            struct.pack_into('<3f8h3f', rows, offset, *hit.position, hit.reference_frame, hit.bsp,
                             0x40, 0, -1, hit.cluster, hit.bsp, hit.sector,
                             atan2(ny, nx), atan2(nz, hypot(nx, ny)), placement.heading)
            jobs.append((52, address, address + 40, address + 60, address + 140))
        process.write(start, bytes(rows))
        active, *counts = native.exchange(session, expected, (guard,), (), deadline, operations=jobs)
        if active != active_bsps or any(count > 20 for count in counts):
            raise ValueError('The loaded navigation changed during the cover query.')
        output = process.read(start, len(rows))
        results = []
        for index, count in enumerate(counts):
            offset = index * COVER_QUERY_STRIDE
            bits = output[offset + 40:offset + 60]
            values = struct.unpack_from('<20fH', output, offset + 60)
            distances = tuple(d if enabled else None for enabled, d in zip(bits, values))
            if (any(v not in (0, 1) for v in bits) or sum(bits) != count or values[-1] & ~0x10
                    or any(d is not None and (not isfinite(d) or d < 0) for d in distances)):
                raise ValueError('Sapien returned an invalid cover trace.')
            results.append((distances, bool(values[-1] & 0x10)))
        yield zip(batch, results)


def cover_flags(distances, lean, offset=None, *, mobile=False):
    """An offset also applies Reach's cover-edge placement clearance check."""
    if offset is not None:
        near = tuple(d is not None and d < .4 for d in distances)
        for i, close in enumerate(near):
            if close and ((i < 10 and not near[i + 10]) or distances[i] < .9 * offset):
                return None
    paired = any(a is not None and b is not None for a, b in zip(distances[:10], distances[10:]))
    exposure = 'closed' if paired else 'partial' if any(d is not None for d in distances) else 'open'
    return (exposure, 'ground point', *(('wall lean',) if lean else ()), *(('mobile',) if mobile else ()))


def airborne_locations(session, expected, points, deadline, *, cancelled=None):
    """Find each airborne point's cluster and verify open space just above it."""
    points = tuple(dict.fromkeys(points))
    if not points:
        return {}
    if any(len(p) != 3 or any(not isfinite(v) or abs(v) > 100000 for v in p) for p in points):
        raise ValueError('Invalid airborne firing-point position.')
    process = session.process
    start = process.sapien_sync_callback + native.SCRATCH
    at = expected[1][2] + 0x3a4
    guard = at, process.read(at, 12)
    active = loaded_floor_bsps(session, expected, deadline)
    bindings = {}
    for i in range(0, len(points), 31):
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError('Firing-point generation cancelled.')
        window = points[i:i + 31]
        data = b''.join(struct.pack('<6f', x, y, z, x, y, z + .1) for x, y, z in window)
        process.write(start, data)
        operations = [(19, 0, 0, 0, 0)]
        operations.extend((51, start + j * 12, 0, 0, 0) for j in range(len(window) * 2))
        mask, *locations = native.exchange(session, expected, (guard,), (), deadline, operations=operations)
        if mask != active:
            raise ValueError('The loaded BSP set changed during the airborne query.')
        for point, packed, above in zip(window, locations[::2], locations[1::2]):
            bsp, cluster = packed & 0xff, packed >> 8
            other_bsp, other_cluster = above & 0xff, above >> 8
            if (bsp < 16 and other_bsp < 16 and cluster < 255 and other_cluster < 255
                    and active & 1 << bsp and active & 1 << other_bsp):
                bindings[point] = (bsp, cluster)
    return bindings


def airborne_grid(owner, deadline, vertices, retained, bsp, heading, lattice, clearance, cancelled):
    bindings = GroundBindings(owner, deadline)
    requested = {frame for _, frame in (*vertices, *retained) if frame is not None}
    anchors = bindings.transforms(requested)
    if anchors.keys() != requested:
        raise ValueError('Load the area’s reference frames in Sapien before generating airborne points.')

    def world(entry):
        position, frame = entry
        return anchors[frame].point(position, to_world=True) if frame is not None else position

    outline = tuple(map(world, vertices))
    edits.validate_outline('AI area', (), outline)
    existing = tuple(map(world, retained))
    points = tuple(p for p in lattice(outline) if floors.has_clearance(p, existing, clearance))
    locations = airborne_locations(owner.session, owner.expected, points, deadline, cancelled=cancelled)
    accepted = []
    for position, (actual_bsp, _) in locations.items():
        if (bsp < 0 or actual_bsp == bsp) and floors.has_clearance(position, accepted, clearance):
            accepted.append(position)
            if len(accepted) > floors.MAX_AIRBORNE_POINTS:
                raise ValueError(f'Increase the spacing to generate at most {floors.MAX_AIRBORNE_POINTS} airborne points at once.')
    current = bindings.transforms(anchors)
    for frame, anchor in anchors.items():
        bindings.check_grid_pose(current.get(frame), anchor)
    return tuple(FiringPlacement(p, (0., 0., 1.), heading, ground=False) for p in accepted)


def floor_sector(session, origin, distance, deadline, expected=None, *, reference_frames=None):
    """Cast down from a world position. A moving hit returns frame-local coordinates."""
    return sector_ray(session, origin, (0., 0., -distance), deadline, expected, reference_frames=reference_frames)


def sector_ray(session, origin, vector, deadline, expected=None, *, reference_frames=None):
    packed,data=_collision_data(session,origin,vector,deadline,expected)
    return _sector_hit(packed, data, reference_frames)


def sector_trace(session, origin, vector, deadline, expected=None, *, reference_frames=None):
    """Return the world collision independently of which sector can be used."""
    packed, data = _collision_data(session, origin, vector, deadline, expected)
    contact = _world_hit(data, origin, vector)
    hit = _sector_hit(packed, data, reference_frames)
    if contact is not None:
        return contact.position, hit
    if hit is not None:
        raise ValueError('Sapien returned a floor sector without its world collision.')
    return None, None


def _sector_hit(packed, data, reference_frames):
    from ..mantini.mantini_spatial_native import FloorSector
    if packed & 0x80000000:return None
    frame, bsp = struct.unpack_from('<hh', data, 44)
    packed_bsp, sector = struct.unpack('<hh', struct.pack('<I', packed))
    if packed_bsp < 0 or sector < 0:
        return None
    if frame not in ({-1} if reference_frames is None else reference_frames):
        return None
    if bsp != packed_bsp:
        # A moving-platform hit reports its frame with a location BSP of -1.
        # The returned sector identifier still packs the owning BSP.
        if frame < 0 or bsp != -1:
            return None
        bsp = packed_bsp
    hit = data[64:]
    kind = struct.unpack_from('<i', hit)[0]
    location = struct.unpack_from('<4B', hit, 0x14)
    cluster = location[1] if location[:2] == location[2:] and location[0] == bsp else -1
    return FloorSector(struct.unpack_from('<3f', data, 32), frame, bsp, sector, kind,
                       struct.unpack_from('<i', hit, 0x54)[0],
                       struct.unpack_from('<i', hit, 0x3c)[0] if kind == 3 else -1,
                       struct.unpack_from('<3f', hit, 0x2c), cluster)


def object_position(session, handle, deadline):
    """Bounded read for the explicit area playtest; no runtime-object scan."""
    native.require_ready(session.process)
    p = session.process; slot = p.sapien_sync_callback+native.SCRATCH+0x600
    expected = session.info().connections, native.model_context(p)
    root = expected[1][2]
    result = native.exchange(session, expected, [(root+0x3a4, p.read(root+0x3a4, 12))], [], deadline,
                             operations=[(7, handle, slot, 0, 0)])[0]
    if not result: raise RuntimeError('The inspected actor no longer exists')
    return struct.unpack('<3f', p.read(slot, 12))

