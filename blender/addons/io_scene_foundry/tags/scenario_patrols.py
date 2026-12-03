"""Reach squad patrol definitions, with stable editor identities and named references."""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from math import isfinite
import re

from .scenario_ai import block, value
from . import scenario_reference_frames as reference_frames
from . import scenario_script_point_sources as sources

BLOCK = 'squad patrols'
TIMES = ('hold', 'search', 'pause', 'cooldown')
POSITIONS = {'ai_squad_patrol_enable': {2: (0,)}}


@dataclass(frozen=True)
class Waypoint:
    uid: str
    position: tuple
    frame: int = -1
    bsp: int = -1
    sector_bsp: int = -1
    sector: int = -1


@dataclass(frozen=True)
class Destination:
    uid: str
    objective: str = ''
    hold: float = 0.
    search: float = 0.
    pause: float = 0.
    cooldown: float = 0.


@dataclass(frozen=True)
class Transition:
    uid: str
    start: str
    end: str
    waypoints: tuple = ()


@dataclass(frozen=True)
class Patrol:
    uid: str
    name: str
    squads: tuple = ()
    points: tuple = ()
    transitions: tuple = ()
    folder: int = -1


@dataclass(frozen=True)
class Catalog:
    revision: str
    rows: tuple
    squads: tuple = ()
    objectives: tuple = ()
    bsps: tuple = ()
    frames: tuple = ()


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int
    frame_draft: Catalog | None = None


def encode(cat):
    data = asdict(cat)
    data['frames'] = [frame.pack().hex() for frame in cat.frames]
    return json.dumps(data)


def decode(text):
    data = json.loads(text)
    rows = []
    for p in data['rows']:
        rows.append(Patrol(**dict(p, squads=tuple(p['squads']), points=tuple(Destination(**d) for d in p['points']),
            transitions=tuple(Transition(**dict(t, waypoints=tuple(Waypoint(**dict(w, position=tuple(w['position']))) for w in t['waypoints']))) for t in p['transitions']))))
    frames = tuple(reference_frames.Frame.decode(bytes.fromhex(raw)) for raw in data.get('frames', ()))
    return Catalog(data['revision'], tuple(rows), *(tuple(data.get(k, ())) for k in ('squads', 'objectives', 'bsps')), frames)


def waypoint_frame(catalog, waypoint):
    index = waypoint.frame
    return catalog.frames[index] if 0 <= index < len(catalog.frames) else None


def waypoint_pose(catalog, waypoint):
    return waypoint.position, waypoint.bsp, waypoint_frame(catalog, waypoint) or waypoint.frame


def binding_requests(edit):
    before = {w.uid: w for p in edit.before.rows for t in p.transitions for w in t.waypoints}
    for patrol in edit.after.rows:
        for transition in patrol.transitions:
            for waypoint in transition.waypoints:
                previous = before.get(waypoint.uid)
                if (waypoint.frame >= 0 or previous and previous.frame >= 0) and (
                        previous is None or waypoint_pose(edit.before, previous) != waypoint_pose(edit.after, waypoint)):
                    yield waypoint, waypoint_frame(edit.after, waypoint)


def check_binding(waypoint, binding, bsp_count):
    if not (0 <= binding[0] < bsp_count and 0 <= binding[1] <= 32767 and waypoint.bsp in (-1, binding[0])):
        raise ValueError('The patrol waypoint has an invalid sector attachment. Check its floor position.')


def finish_bindings(document, draft, bindings):
    for patrol, row in zip(draft.rows, block(document.tag.root(), BLOCK), strict=True):
        for transition, child in zip(patrol.transitions, block(row, 'transitions'), strict=True):
            for waypoint, target in zip(transition.waypoints, block(child, 'waypoints'), strict=True):
                if waypoint.uid in bindings:
                    binding = bindings[waypoint.uid]
                    check_binding(waypoint, binding, len(draft.bsps))
                    target.field('bsp index').set(binding[0])
                    target.field('sector index').set(binding[1])


def used_frames(catalog):
    return {frame for patrol in catalog.rows for transition in patrol.transitions for waypoint in transition.waypoints
            if (frame := waypoint_frame(catalog, waypoint)) is not None}


def values(cat, *, framed=False):
    return tuple((p.name, p.squads, tuple((d.objective, *(getattr(d, n) for n in TIMES)) for d in p.points),
        tuple((next((i for i,d in enumerate(p.points) if d.uid == t.start), -1),
               next((i for i,d in enumerate(p.points) if d.uid == t.end), -1),
               tuple((w.position, (waypoint_frame(cat, w) or w.frame) if framed else w.frame, w.bsp,
                      w.sector_bsp, w.sector) for w in t.waypoints)) for t in p.transitions), p.folder) for p in cat.rows)


def named(names, index):return names[index] if 0 <= index < len(names) else ('' if index == -1 else f'#index:{index}')


def catalog(doc, identities=None, namespaces=None):
    root = doc.tag.root()
    squads = tuple(value(r, 'name') for r in block(root, 'squads'))
    objectives = tuple(value(r, 'name') for r in block(root, 'ai objectives'))
    if namespaces:squads,objectives=namespaces
    bsps = tuple(ref.RelativePath if (ref:=doc.reference(r, 'structure bsp')) else '' for r in block(root, 'structure bsps'))
    rows = []
    for pi, row in enumerate(block(root, BLOCK)):
        prior = identities.rows[pi] if identities and pi < len(identities.rows) else None
        uid = prior.uid if prior else f'patrol:{pi}'
        points = tuple(Destination(prior.points[i].uid if prior and i < len(prior.points) else f'{uid}:point:{i}',
            named(objectives, value(p, 'objective')), *(value(p, n+' time') for n in TIMES)) for i,p in enumerate(block(row, 'points')))
        transitions = []
        for ti, t in enumerate(block(row, 'transitions')):
            old = prior.transitions[ti] if prior and ti < len(prior.transitions) else None
            key = old.uid if old else f'{uid}:transition:{ti}'
            waypoints = tuple(Waypoint(old.waypoints[wi].uid if old and wi < len(old.waypoints) else f'{key}:waypoint:{wi}',
                tuple(value(w, 'position').to_array()), *(value(w, n) for n in ('reference frame', 'structure bsp', 'bsp index', 'sector index')))
                for wi,w in enumerate(block(t, 'waypoints')))
            transitions.append(Transition(key, named(tuple(d.uid for d in points), value(t,'point1')),
                                          named(tuple(d.uid for d in points), value(t,'point2')), waypoints))
        rows.append(Patrol(uid, value(row,'name'), tuple(named(squads,value(s,'squad')) for s in block(row,'squads')),
                           points, tuple(transitions), value(row,'editor folder')))
    cat = Catalog('', tuple(rows), squads, objectives, bsps, reference_frames.catalog(doc))
    return replace(cat, revision=sha256(repr(values(cat)).encode()).hexdigest())


def read(path, root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:return catalog(doc)


def validate(edit, actual):
    if edit.before.revision != actual.revision or values(edit.before) != values(actual):
        raise ValueError('Patrols changed on disk. Reload patrols before saving.')
    if edit.before.frames and values(edit.before, framed=True) != values(actual, framed=True):
        raise ValueError('A patrol reference frame changed on disk. Reload patrols before saving.')
    if len(edit.after.rows) > 16:raise ValueError('Reach supports at most 16 squad patrols.')
    names = [p.name.casefold() for p in edit.after.rows]
    if len(set(names)) != len(names):raise ValueError('Use unique patrol names.')
    identities = set();assigned = set()
    for p in edit.after.rows:
        old = next((r for r in edit.before.rows if r.uid == p.uid), None)
        if (not old or p.name != old.name) and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,126}', p.name):
            raise ValueError('Use a patrol name with letters, digits and underscores, starting with a letter or underscore.')
        if len(p.squads)>64 or len(p.points)>48 or len(p.transitions)>256:raise ValueError('Patrol exceeds Reach member, destination or transition limits.')
        if not -1 <= p.folder <= 32767:raise ValueError('Invalid patrol editor folder.')
        for squad in p.squads:
            if squad.startswith('#index:') and (not old or squad not in old.squads):raise ValueError('Choose an available squad.')
            if squad and squad in assigned:raise ValueError(f'{squad}: assign a squad to only one patrol.')
            if squad:assigned.add(squad)
        for d in p.points:
            if d.objective.startswith('#index:') and not (old and any(q.uid==d.uid and q.objective==d.objective for q in old.points)):
                raise ValueError('Choose an available objective.')
            if any(not isfinite(getattr(d,n)) or not 0 <= getattr(d,n) <= 3.4028234e38 for n in TIMES):raise ValueError('Patrol timings must be finite and nonnegative.')
        point_ids = {d.uid for d in p.points};pairs = set()
        for t in p.transitions:
            if t.start not in point_ids or t.end not in point_ids or t.start==t.end:raise ValueError('Connect two different patrol destinations.')
            pair=frozenset((t.start,t.end))
            if pair in pairs:raise ValueError('A transition already connects these destinations. Transitions work in both directions.')
            pairs.add(pair)
            if len(t.waypoints)>10:raise ValueError('A patrol transition supports at most 10 waypoints.')
            for w in t.waypoints:
                if len(w.position)!=3 or not all(isfinite(x) and abs(x)<=3.4028234e38 for x in w.position):raise ValueError('Invalid waypoint position.')
                previous=next((x for ot in old.transitions for x in ot.waypoints if x.uid==w.uid),None) if old else None
                if previous is None or waypoint_pose(edit.after, w) != waypoint_pose(edit.before, previous):
                    if w.frame != -1:
                        frame = waypoint_frame(edit.after, w)
                        if frame is None:
                            raise ValueError('Choose a valid reference frame for the waypoint.')
                        frame.validate_new()
                    if not -1 <= w.bsp < len(actual.bsps):
                        raise ValueError('Choose an available BSP for the waypoint.')
        for row in (p,*p.points,*p.transitions,*(w for t in p.transitions for w in t.waypoints)):
            if not row.uid or row.uid in identities:raise ValueError('Duplicate patrol identity. Use the patrol duplication controls.')
            identities.add(row.uid)


def resolve(name, names, label):
    if not name:return -1
    if name.startswith('#index:'):return int(name.split(':')[1])
    indices = [i for i,n in enumerate(names) if n==name]
    if len(indices)!=1:raise ValueError(f'{label} {name!r} is missing or ambiguous. Update the patrol assignment.')
    return indices[0]


def check_compiled_names(doc, renamed):
    strings=value(doc.tag.root(),'script string data')
    for row in block(doc.tag.root(),'hs syntax datums'):
        # Patrol names are string IDs, not patrol indices. Guard compiled
        # literals too, even if source files have already been changed.
        if value(row,'type')!=11 or not value(row,'flags')&1 or value(row,'flags')&20:continue
        offset=value(row,'source_offset')
        name=strings[offset:].split(b'\0',1)[0].decode('ascii',errors='replace').casefold() if 0<=offset<len(strings) else ''
        if name in renamed:raise ValueError(f'A compiled script still uses {name}. Update and compile its references separately before renaming or deleting the patrol.')


def defer_targets(doc, edit):
    """Stage removals before target compaction; resolve new targets afterwards."""
    if edit is None:return None,{}
    available=catalog(doc,edit.before);validate(edit,available)
    pending={};rows=[]
    for p in edit.after.rows:
        squads=[];points=[]
        for i,name in enumerate(p.squads):
            if name and not name.startswith('#index:') and name not in available.squads:
                pending[(p.uid,i)]=name;name=''
            squads.append(name)
        for q in p.points:
            name=q.objective
            if name and not name.startswith('#index:') and name not in available.objectives:
                pending[q.uid]=name;name=''
            points.append(replace(q,objective=name))
        rows.append(replace(p,squads=tuple(squads),points=tuple(points)))
    return Edit(edit.before,replace(edit.after,rows=tuple(rows))),pending


def finish_targets(doc, saved, pending):
    if saved is None:return None
    if draft := saved.frame_draft:
        selectors = frame_selectors(doc, draft, append=True)
        changed = 0
        for p, row in zip(draft.rows, block(doc.tag.root(), BLOCK), strict=True):
            updated = False
            for t, transition in zip(p.transitions, block(row, 'transitions'), strict=True):
                for w, child in zip(t.waypoints, block(transition, 'waypoints'), strict=True):
                    index = selectors.get(w.frame, w.frame)
                    field = child.field('reference frame')
                    if field.value != index:
                        field.set(index)
                        updated = True
            changed += updated
        saved = replace(saved, count=max(saved.count, changed), frame_draft=None)
    current=catalog(doc,saved.catalog)
    if not pending:return replace(saved,catalog=current)
    rows=tuple(replace(p,squads=tuple(pending.get((p.uid,i),n) for i,n in enumerate(p.squads)),
        points=tuple(replace(q,objective=pending.get(q.uid,q.objective)) for q in p.points)) for p in current.rows)
    result=stage(doc,Edit(current,replace(current,rows=rows)),check_sources=False)
    return replace(result,count=max(saved.count,result.count))


def frame_selectors(doc, draft, *, append):
    table = list(reference_frames.catalog(doc))
    slots = {w.frame for p in draft.rows for t in p.transitions for w in t.waypoints
             if waypoint_frame(draft, w) is not None}
    result = {}
    for i in sorted(slots):
        frame = draft.frames[i]
        if i < len(table) and table[i] == frame:
            result[i] = i
        elif frame in table:
            result[i] = table.index(frame)
        elif append:
            result[i] = reference_frames.ensure(doc, frame)
            table.append(frame)
        else:
            result[i] = -1
    return result


def stage(doc, edit, *, baseline=None, bindings=None, check_sources=True, namespaces=None, defer_frames=False,
          deferred_bindings=()):
    if edit is None:return None
    actual = baseline or catalog(doc, edit.before)
    validate(edit, actual)
    if not edit.before.frames and actual.frames:
        edit = replace(edit, before=replace(edit.before, frames=actual.frames))
    if not edit.after.frames and actual.frames:
        edit = replace(edit, after=replace(edit.after, frames=actual.frames))
    renamed = {r.name.casefold():None for r in edit.before.rows if not any(n.uid==r.uid and n.name==r.name for n in edit.after.rows)}
    # Patrol references are string IDs. Never silently leave compiled name
    # literals stale: referenced names must be changed in scripts separately.
    if renamed and check_sources:
        check_compiled_names(doc,renamed)
        sources.stage_renames(doc,renamed,reference_type='squad_patrol',positions=POSITIONS)
    available = catalog(doc,namespaces=namespaces)
    frame_slots = frame_selectors(doc, edit.after, append=not defer_frames)
    rows=block(doc.tag.root(),BLOCK)
    originals={p.uid:rows.snapshot(i) for i,p in enumerate(edit.before.rows)}
    rows.clear()
    for p in edit.after.rows:
        row=rows[rows.paste(len(rows),originals[p.uid]) if p.uid in originals else rows.add()]
        row.field('name').set(p.name);row.field('editor folder').set(p.folder)
        members=block(row,'squads');members.clear()
        for name in p.squads:members[members.add()].field('squad').set(resolve(name,available.squads,'Squad'))
        points=block(row,'points');points.clear()
        for d in p.points:
            child=points[points.add()];child.field('objective').set(resolve(d.objective,available.objectives,'Objective'))
            for n in TIMES:child.field(n+' time').set(getattr(d,n))
        transitions=block(row,'transitions');transitions.clear()
        for t in p.transitions:
            child=transitions[transitions.add()]
            child.field('point1').set(next(i for i,d in enumerate(p.points) if d.uid==t.start))
            child.field('point2').set(next(i for i,d in enumerate(p.points) if d.uid==t.end))
            waypoints=block(child,'waypoints')
            for w in t.waypoints:
                target=waypoints[waypoints.add()];f=target.field('position');f.set(type(f.value)(*w.position))
                target.field('reference frame').set(frame_slots.get(w.frame, w.frame));target.field('structure bsp').set(w.bsp)
                previous=next((x for op in edit.before.rows for ot in op.transitions for x in ot.waypoints if x.uid==w.uid),None)
                binding=(bindings or {}).get(w.uid)
                same = previous and waypoint_pose(edit.before, previous) == waypoint_pose(edit.after, w)
                if (not same and (w.frame != -1 or previous and previous.frame != -1)
                        and binding in (None, (-1,-1)) and w.uid not in deferred_bindings):
                    raise ValueError('Validate the waypoint’s new reference frame and ground sector before saving.')
                if binding is None:
                    binding = (w.sector_bsp, w.sector) if same else (-1,-1)
                if binding != (-1, -1):
                    check_binding(w, binding, len(available.bsps))
                target.field('bsp index').set(binding[0]);target.field('sector index').set(binding[1])
    result=catalog(doc,edit.after,namespaces=namespaces)
    count = sum(a!=b for a,b in zip(values(edit.before),values(result)))+abs(len(edit.before.rows)-len(result.rows))
    return Saved(result, count, edit.after if defer_frames and frame_slots else None)
