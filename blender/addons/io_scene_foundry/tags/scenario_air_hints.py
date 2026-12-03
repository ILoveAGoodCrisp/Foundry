"""Reach avoidance volumes and flying-AI routes; unrelated hints stay intact."""
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from hashlib import sha256
import json
from math import dist, isfinite
import re

from .scenario_ai import block, value, authoring_restriction
from .scenario_navigation import set_position

GROUP = 'ai user hint data'
BLOCKS = {'AVOIDANCE': ('volume avoidance hints', 72, 'user_hint_volume_avoidance_struct'),
          'FLIGHT': ('flight hints', 60, 'user_hint_flight_block'),
          'SPLINE': ('spline hints', 84, 'user_hint_spline_block')}
ROUTE_POINT_LIMITS = {'FLIGHT': 10, 'SPLINE': 32}
AREA_POINT_LIMIT = 64


@dataclass(frozen=True)
class Hint:
    uid: str
    kind: str
    points: tuple
    bsp: int = 0
    name: str = ''
    shape: str = 'sphere'
    radius: float = 1.
    height: float = 2.
    direction: tuple = (0., 0., 1.)
    tangents: tuple = ()
    flags: tuple = ()
    interval: float = 1.
    areas: tuple = ()


@dataclass(frozen=True)
class Catalog:
    revision: str
    rows: tuple
    bsps: tuple
    areas: tuple = ()
    layout: tuple = ()
    flight_slots: tuple = ()


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog
    navigation: tuple = ()


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int


def encode(cat): return json.dumps(asdict(cat))


def decode(text):
    data = json.loads(text)
    rows = []
    for row in data['rows']:
        row = dict(row)
        for name in ('points', 'tangents', 'areas'): row[name] = tuple(map(tuple, row[name]))
        for name in ('direction', 'flags'): row[name] = tuple(row[name])
        rows.append(Hint(**row))
    layout = tuple((zone, tuple(map(tuple, areas))) for zone, areas in data.get('layout', ()))
    return Catalog(data['revision'], tuple(rows), tuple(data['bsps']), tuple(map(tuple, data['areas'])), layout,
                   tuple(map(tuple, data.get('flight_slots', ()))))


def values(cat):
    return tuple(tuple((k, v) for k, v in asdict(row).items() if k != 'uid') for row in cat.rows)


def vector(row, name): return tuple(value(row, name).to_array())


def area_rows(doc):
    return [(zi, ai, z, a) for zi, z in enumerate(block(doc.tag.root(), 'zones'))
            for ai, a in enumerate(block(z, 'areas'))]


def navigation_changes(changes):
    """Retain only the navigation fields which determine flight assignments."""
    result = []
    for key, change in changes.items():
        create = change.get('create')
        if create or set(change) & {'name', 'delete', 'bsp'}:
            result.append((tuple(map(int, key.split(':'))), create is not None, bool(change.get('delete')),
                           change.get('name', (create or {}).get('name')),
                           change.get('bsp', (create or {}).get('bsp'))))
    return tuple(sorted(result))


@lru_cache(maxsize=8)
def area_slots(layout, changes):
    """Map navigation's stable draft slots to saved and projected raw tag names."""
    edits = {slot: (create, deleted, name, bsp) for slot, create, deleted, name, bsp in changes}
    unchanged = (False, False, None, None)
    zones = list(layout)
    slots = {}
    for slot, create, *_ in changes:
        if create and len(slot) == 1:
            if slot[0] != len(zones):
                raise ValueError('The flight route and AI zone drafts use different source layouts.')
            zones.append((None, ()))
    for zi, (original_zone, original_areas) in enumerate(zones):
        _, deleted, name, _ = edits.get((zi,), unchanged)
        zone = original_zone if name is None else name
        areas = list(original_areas)
        for slot, create, *_ in changes:
            if create and len(slot) == 2 and slot[0] == zi:
                if slot[1] != len(areas):
                    raise ValueError('The flight route and AI area drafts use different source layouts.')
                areas.append((None, -1))
        for ai, (original_area, saved_bsp) in enumerate(areas):
            _, removed, name, bsp = edits.get((zi, ai), unchanged)
            before = (original_zone, original_area) if original_area is not None else None
            after = None if deleted or removed else (zone, original_area if name is None else name)
            slots[f'{zi}:{ai}'] = before, after, saved_bsp if bsp is None else bsp
    return slots


def inherited(edit):
    if not edit.navigation:
        return edit.before
    slots = area_slots(edit.before.layout, edit.navigation)
    flights = iter(edit.before.flight_slots)
    rows = []
    for hint in edit.before.rows:
        if hint.kind == 'FLIGHT':
            keys = next(flights)
            hint = replace(hint, areas=tuple(sorted({slots[key][1] for key in keys if slots[key][1] is not None})))
        rows.append(hint)
    return replace(edit.before, areas=tuple(after for _, after, _ in slots.values() if after is not None), rows=tuple(rows))


def project_document(doc, changes):
    """Apply only names, BSP indices and slot compaction to a detached flight-planning tag."""
    zones = block(doc.tag.root(), 'zones')
    for slot, create, _, name, bsp in changes:
        rows = zones if len(slot) == 1 else block(zones[slot[0]], 'areas')
        if create and rows.add() != slot[-1]:
            raise ValueError('The flight planning copy does not match the AI navigation draft.')
        row = rows[slot[-1]]
        if name is not None:
            row.field('name').set(name)
        if bsp is not None:
            row.field('bsp index').set(bsp)
    for slot, _, deleted, _, _ in reversed(changes):
        if deleted:
            rows = zones if len(slot) == 1 else block(zones[slot[0]], 'areas')
            rows.delete(slot[-1])


def catalog(doc, identities=None):
    root = doc.tag.root(); groups = block(root, GROUP); rows = []
    bsps = tuple((r.ShortName if (r := doc.reference(b, 'structure bsp')) else '') for b in block(root, 'structure bsps'))
    areas = tuple((value(z, 'name'), value(a, 'name')) for _, _, z, a in area_rows(doc))
    links = {}; slots = {}
    for zi, ai, z, a in area_rows(doc):
        for ref in block(a, 'flight_hints'):
            index = value(ref, 'flight hint index')
            links.setdefault(index, set()).add((value(z, 'name'), value(a, 'name')))
            slots.setdefault(index, set()).add(f'{zi}:{ai}')
    prior = {kind: [h for h in identities.rows if h.kind == kind] for kind in BLOCKS} if identities else {}
    if len(groups):
        for kind, (name, _, _) in BLOCKS.items():
            for i, r in enumerate(block(groups[0], name)):
                uid = prior[kind][i].uid if i < len(prior.get(kind, ())) else f'{kind}:{i}'
                if kind == 'AVOIDANCE':
                    row = Hint(uid, kind, (vector(r, 'origin'),), value(r, 'bsp'), shape=value(r, 'type'),
                        radius=value(r, 'radius'), height=value(r, 'height'), direction=vector(r, 'facing vector'))
                elif kind == 'FLIGHT':
                    row = Hint(uid, kind, tuple(vector(p, 'point') for p in block(r, 'points')), bsp=-1, areas=tuple(sorted(links.get(i, ()))))
                else:
                    points = block(r, 'control points')
                    row = Hint(uid, kind, tuple(vector(p, 'point') for p in points), value(r, 'bsp'), value(r, 'name'),
                        radius=value(r, 'radius'), interval=value(r, 'time between points'),
                        tangents=tuple(vector(p, 'tangent') for p in points), flags=tuple(p.field('flags').get_flag('no attach-detach') for p in points))
                rows.append(row)
    # Ignore generated lengths/intersections/area indices in the authoring
    # revision. Native postprocessing is allowed to refresh those fields.
    layout = tuple((value(z, 'name'), tuple((value(a, 'name'), value(a, 'bsp index')) for a in block(z, 'areas')))
                   for z in block(root, 'zones'))
    cat = Catalog('', tuple(rows), bsps, areas, layout,
                  tuple(tuple(sorted(slots.get(i, ()))) for i in range(sum(h.kind == 'FLIGHT' for h in rows))))
    return replace(cat, revision=sha256(repr((values(cat), bsps)).encode()).hexdigest())


def read(path, root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc: return catalog(doc)


def after_navigation(doc, edit):
    actual = catalog(doc, edit.before)
    expected = inherited(edit)
    if actual.areas != expected.areas or values(actual) != values(expected):
        raise ValueError('Flight assignments and AI navigation changed independently. Refresh the area selection.')
    return Edit(actual, edit.after)


def validate(edit, actual):
    if edit.before.revision != actual.revision or values(edit.before) != values(actual):
        raise ValueError('Flying AI hints changed outside Blender. Reload the navigation editor.')
    ids = set(); names = set()
    for kind in BLOCKS:
        if sum(h.kind == kind for h in edit.after.rows) > (512 if kind == 'AVOIDANCE' else 256):
            raise ValueError('Reach navigation hint limit reached.')
    for h in edit.after.rows:
        if h.uid in ids or not h.uid or h.kind not in BLOCKS: raise ValueError('Invalid or duplicate navigation hint identity.')
        ids.add(h.uid)
        old = next((r for r in edit.before.rows if r.uid == h.uid), None)
        if old and old.kind != h.kind: raise ValueError('A hint cannot change its kind.')
        if h.kind == 'SPLINE' and h.name:
            if h.name.casefold() in names: raise ValueError('Spline names must be unique.')
            names.add(h.name.casefold())
        if old == h: continue # Preserve legacy unset BSPs and unfinished paths.
        if h.kind != 'FLIGHT' and not 0 <= h.bsp < len(actual.bsps): raise ValueError('Choose a BSP for this hint.')
        count = len(h.points)
        if not (count == 1 if h.kind == 'AVOIDANCE' else 2 <= count <= ROUTE_POINT_LIMITS[h.kind]):
            raise ValueError('Use one volume origin, 2–10 flight points, or 2–32 spline points.')
        vectors = (*h.points, *h.tangents, h.direction)
        if any(len(p) != 3 or any(not isfinite(v) or abs(v) > 1e8 for v in p) for p in vectors): raise ValueError('Invalid hint coordinates.')
        if h.kind != 'AVOIDANCE' and any(dist(a, b) < .0001 for a, b in zip(h.points, h.points[1:])):
            raise ValueError('Neighbouring route points must be distinct.')
        if not all(isfinite(v) and 0 <= v < 1e6 for v in (h.radius, h.height, h.interval)) or h.radius <= 0:
            raise ValueError('Use a positive radius and finite, nonnegative dimensions and timings.')
        if h.kind == 'AVOIDANCE':
            if h.shape not in ('sphere', 'pill'): raise ValueError('Choose a sphere or capsule.')
            if h.shape == 'pill' and (h.height <= 0 or abs(sum(v*v for v in h.direction)-1) > .001):
                raise ValueError('A capsule needs a positive length and a unit direction.')
        if h.kind == 'FLIGHT':
            if len(set(h.areas)) != len(h.areas) or any(a not in actual.areas for a in h.areas): raise ValueError('Choose an existing AI zone and area for the flight route.')
            if any(actual.areas.count(a) != 1 for a in h.areas): raise ValueError('Use uniquely named AI zones and areas for flight assignments.')
        if h.kind == 'SPLINE':
            if len(h.tangents) != count or len(h.flags) != count or any(type(f) is not bool for f in h.flags): raise ValueError('Every spline point needs a tangent and segment flag.')
            if any(sum(v*v for v in t) < .0001 for t in h.tangents): raise ValueError('Spline tangents cannot have zero length.')
            if h.name and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,126}', h.name): raise ValueError('Use letters, digits and underscores for a spline name.')
    assigned = {pair for h in edit.after.rows if h.kind == 'FLIGHT' for pair in h.areas}
    for pair in assigned:
        before = tuple(h for h in edit.before.rows if h.kind == 'FLIGHT' and pair in h.areas)
        after = tuple(h for h in edit.after.rows if h.kind == 'FLIGHT' and pair in h.areas)
        if after != before and (len(after) > 10 or sum(len(h.points) for h in after) > AREA_POINT_LIMIT):
            raise ValueError('An AI area supports at most ten flight hints and 64 flight points.')



def guard_names(doc, edit):
    from . import scenario_patrols as patrols, scenario_script_point_sources as sources
    after = {h.uid: h for h in edit.after.rows}
    renamed = {h.name for h in edit.before.rows if h.kind == 'SPLINE' and h.name and (h.uid not in after or after[h.uid].name != h.name)}
    if renamed:
        sources.stage_renames(doc, {name: None for name in renamed}, reference_type='spline',
                             positions={'cs_attach_to_spline': {1: (0,), 3: (2,)}})
        patrols.check_compiled_names(doc, renamed)


def validate_compiled(cat, derived):
    if derived.get('values') != values(cat): raise ValueError('Flying-AI routes are still syncing.')
    volumes = [h for h in cat.rows if h.kind == 'AVOIDANCE']
    splines = [h for h in cat.rows if h.kind == 'SPLINE']
    if len(derived.get('volumes', ())) != len(volumes) or len(derived.get('splines', ())) != len(splines):
        raise ValueError('The live navigation rebuild is incomplete. Sync again before saving.')
    for h, (lengths, intersections) in zip(splines, derived['splines']):
        if len(lengths) != len(h.points) or any(not isfinite(v) or v < 0 for v in lengths):
            raise ValueError('The live spline lengths are incomplete. Sync again before saving.')
        # Native compilation retains -1 entries for unbound spline ends.
        if any(not -1 <= index < len(volumes) or any(not isfinite(v) for v in (*point, *tangent))
               for index, point, tangent in intersections):
            raise ValueError('The live spline intersections are invalid. Sync again before saving.')


def stage(doc, edit, derived=None, *, preparing=False):
    if edit is None: return None
    actual = catalog(doc); validate(edit, actual)
    if values(edit.before) == values(edit.after): return None
    restriction = authoring_restriction(doc)
    if restriction: raise ValueError(restriction)
    guard_names(doc, edit)
    if derived is None and not preparing: raise ValueError('Connect Sapien Live View to rebuild flying-AI routes before saving.')
    if derived is not None:
        validate_compiled(edit.after, derived)
        if derived.get('area_layout', actual.areas) != actual.areas:
            raise ValueError('The saved navigation layout and live flight rebuild differ. Finish syncing navigation and rebuild the flight routes before saving.')
    groups = block(doc.tag.root(), GROUP); group = groups[0] if len(groups) else groups[groups.add()]
    for kind, (name, _, _) in BLOCKS.items():
        rows = block(group, name)
        old = {h.uid: rows.snapshot(i) for i, h in enumerate(r for r in edit.before.rows if r.kind == kind)}
        rows.clear()
        for h in (r for r in edit.after.rows if r.kind == kind):
            row = rows[rows.paste(len(rows), old[h.uid]) if h.uid in old else rows.add()]
            if kind == 'AVOIDANCE':
                row.field('type').set(h.shape); set_position(row, 'origin', h.points[0]); row.field('radius').set(h.radius)
                set_position(row, 'facing vector', h.direction); row.field('height').set(h.height); row.field('bsp').set(h.bsp)
            elif kind == 'FLIGHT':
                points = block(row, 'points'); points.clear()
                for p in h.points: set_position(points[points.add()], 'point', p)
            else:
                for n, v in (('name', h.name), ('radius', h.radius), ('time between points', h.interval), ('bsp', h.bsp)): row.field(n).set(v)
                points = block(row, 'control points'); points.clear()
                for p, tangent, flag in zip(h.points, h.tangents, h.flags):
                    point = points[points.add()]; set_position(point, 'point', p); set_position(point, 'tangent', tangent)
                    point.field('flags').set_flag('no attach-detach', flag)
    flights = [h for h in edit.after.rows if h.kind == 'FLIGHT']
    original_flights = [h for h in edit.before.rows if h.kind == 'FLIGHT']
    for _, _, zone, area in area_rows(doc):
        key = (value(zone, 'name'), value(area, 'name'))
        rows = block(area, 'flight_hints')
        previous = [(value(r, 'flight hint index'), rows.snapshot(i)) for i,r in enumerate(rows)]
        rows.clear()
        for i, h in enumerate(flights):
            if key not in h.areas: continue
            old = next(((j,r) for j,r in enumerate(original_flights) if r.uid == h.uid), None)
            if old and old[1].points == h.points:
                copies = [data for index,data in previous if index == old[0]]
                if copies:
                    if len(rows) + len(copies) > 10: raise ValueError('An AI area supports at most ten flight references.')
                    for data in copies:
                        row = rows[rows.paste(len(rows), data)]; row.field('flight hint index').set(i)
                    continue
                # Legacy scenarios can have unnamed/duplicate areas. An
                # unchanged assignment must not spread into its namesakes.
                if key in old[1].areas and actual.areas.count(key) > 1: continue
            if len(rows) == 10: raise ValueError('An AI area supports at most ten flight routes.')
            if not 0 <= value(area, 'bsp index') < len(actual.bsps): raise ValueError('Set a BSP on the assigned AI area before adding a flight route.')
            row = rows[rows.add()]
            row.field('flight hint index').set(i); row.field('point index').set(0)
            row.field('structure index').set(value(area, 'bsp index'))
    if derived is not None:
        for i, row in enumerate(block(group, BLOCKS['AVOIDANCE'][0])):
            for n, v in zip(('spline_count', 'zone_index', 'area_index'), derived['volumes'][i]): row.field(n).set(v)
        for i, row in enumerate(block(group, BLOCKS['SPLINE'][0])):
            lengths, intersections = derived['splines'][i]
            for p, length in zip(block(row, 'control points'), lengths): p.field('segment arc length').set(length)
            points = block(row, 'volume intersect points'); points.clear()
            for index, position, tangent in intersections:
                p = points[points.add()]; p.field('volume index').set(index); set_position(p, 'point', position); set_position(p, 'tangent', tangent)
    count = sum(h not in edit.before.rows for h in edit.after.rows) + sum(h.uid not in {r.uid for r in edit.after.rows} for h in edit.before.rows)
    return Saved(catalog(doc, edit.after), count)
