"""Reach authored AI cues, named task links and generated runtime definitions."""
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re

from .scenario_ai import block, value, struct as tag_struct, authoring_restriction
from .scenario_navigation import set_position
from .scenario_markers import editor_folder_table, folder_chain
from . import scenario_reference_frames
from .scenario_reference_frames import draft_frame, draft_selector
from .scenario_resources import _copy_struct, _copy_field

BLOCKS = {'FULL': ('full cues', 0x3c8, 'ai_full_cue_block_struct'),
          'QUICK': ('quick cues', 0x3d4, 'ai_quick_cue_block_struct')}
PAYLOADS = ('firing points', 'stimulus', 'combat cue', 'script', 'combat sync action')
SCRIPT_POSITIONS = {'ai_place_cue': {1: (0,)}, 'ai_remove_cue': {1: (0,)}}


@dataclass(frozen=True)
class Cue:
    uid: str
    kind: str
    name: str
    position: tuple = (0., 0., 0.)
    facing: tuple = (0., 0.)
    roll: float = 0.
    frame: int = -1
    bsp: int = -1
    folder: int = -1
    flag: bool = False
    tasks: tuple = ()
    settings: str = '{}'


@dataclass(frozen=True)
class Catalog:
    revision: str
    rows: tuple
    tasks: tuple = ()
    characters: tuple = ()
    weapons: tuple = ()
    bsps: tuple = ()
    templates: tuple = ()
    folders: tuple = ()
    folder_parents: tuple | None = None
    frames: tuple | None = None

    @property
    def folder_table(self):
        return tuple(zip(self.folder_parents, self.folders, strict=True)) if self.folder_parents is not None else ()


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog
    # Selected in the current Blender objective draft, potentially after a
    # different task inherited the same name as a saved task.
    resolved_tasks: frozenset = frozenset()


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int


def packed(data): return json.dumps(data, sort_keys=True, separators=(',', ':'))
def encode(cat): return json.dumps(asdict(cat))
def decode(text):
    data = json.loads(text)
    rows = tuple(Cue(**dict(r, position=tuple(r['position']), facing=tuple(r['facing']), tasks=tuple(map(tuple,r['tasks'])))) for r in data['rows'])
    parents = data.get('folder_parents')
    return Catalog(data['revision'], rows, tuple(map(tuple,data['tasks'])), *(tuple(data[k]) for k in ('characters','weapons','bsps','templates','folders')),
                   folder_parents=tuple(parents) if parents is not None else None,
                   frames=tuple(data['frames']) if data.get('frames') is not None else None)
def values(cat): return tuple(tuple((k,v) for k,v in asdict(r).items() if k!='uid') for r in cat.rows)
def initially_placed(cue):return not cue.flag if cue.kind=='FULL' else bool(cue.tasks)
def named(names, index): return names[index] if 0<=index<len(names) else ('' if index==-1 else f'#index:{index}')
def resolve(name, names, label):
    if not name: return -1
    if name.startswith('#index:'):
        index=int(name[7:])
        if not 0<=index<len(names):raise ValueError(f'{label}: repair the missing reference ({name}) before editing cues.')
        return index
    if names.count(name)!=1: raise ValueError(f'{label}: choose a unique existing entry ({name}).')
    return names.index(name)


def read_struct(row):
    result = {}
    for f in row.fields():
        if not f.clean_name or not f.wire_width and f.type_name not in {'struct','block'}: continue
        if f.type_name=='block': data=[read_struct(r) for r in f.as_block()]
        elif f.type_name=='struct': data=read_struct(f.as_struct())
        else:
            data=f.value
            if hasattr(data,'to_array'): data=list(data.to_array())
            elif hasattr(data,'yaw'): data=[getattr(data,k) for k in ('yaw','pitch','roll') if hasattr(data,k)]
            if isinstance(data,bytes): continue
        result[f.clean_name]=data
    return result


def write_struct(row, data):
    for name, v in data.items():
        f=row.field(name)
        if f is None: raise ValueError('Unknown cue setting: '+name)
        if f.type_name=='block':
            rows=f.as_block();rows.clear()
            for item in v: write_struct(rows[rows.add()],item)
        elif f.type_name=='struct': write_struct(f.as_struct(),v)
        elif f.type_name.endswith('flags'):
            for flag in f.options().names: f.set_flag(flag,flag in v)
        elif hasattr(f.value,'to_array') or hasattr(f.value,'yaw'): f.set(type(f.value)(*v))
        else: f.set(v)


def ai_globals(root):
    from .backend import read_only_tags, TagDocument
    # Read-only project junctions are also used by isolated playtest kits.
    def opened(relative):
        parts=Path(relative.replace('\\','/'));path=(Path(root)/parts).resolve()
        resolved_root=path
        for _ in parts.parts:resolved_root=resolved_root.parent
        return TagDocument(path,tags_root=resolved_root,game='reach',must_exist=True)
    with read_only_tags(), opened('globals/globals.globals') as globals:
        ref=globals.reference(globals.tag.root(),'ai globals ref')
        if ref is None: raise ValueError('This project has no AI globals reference.')
        path=ref.RelativePathWithExtension
    return opened(path)


def template_rows(doc): return block(block(doc.tag.root(),'data')[0],'cue templates')
def templates(root):
    from .backend import read_only_tags
    with read_only_tags(),ai_globals(root) as doc: return tuple(value(r,'name') for r in template_rows(doc))


def task_names(doc):
    return tuple((value(o,'name'),value(t,'name')) for o in block(doc.tag.root(),'ai objectives') for t in block(o,'tasks'))


def palette(doc,name,field):
    return tuple(ref.RelativePath.replace('\\','/') if (ref:=doc.reference(r,field)) else '' for r in block(doc.tag.root(),name))


def palette_names(paths, extension, saved):
    """Convert AI palette paths to cue tag names while keeping native slot order."""
    original = {name.casefold(): name for name in saved}
    names = []
    for path in paths:
        path = str(path).replace('\\', '/')
        if path.casefold().endswith('.' + extension):
            path = path[:-len(extension)-1]
        names.append(original.get(path.casefold(), path))
    return tuple(names)


def filter_refs(cue):
    return _filter_refs(cue.kind, cue.settings)


@lru_cache(maxsize=512)
def _filter_refs(cue_kind, settings):
    data = json.loads(settings)
    refs = []
    for kind in ('character', 'weapon'):
        if cue_kind == 'QUICK':
            if data[kind]:
                refs.append((kind, data[kind]))
        else:
            refs.extend((kind, row[kind]) for row in data['distribution'][kind + 's'])
    return tuple(refs)


def added_filters(edit, baseline):
    saved = {'character': baseline.characters, 'weapon': baseline.weapons}
    return {(kind, path) for cue in edit.after.rows if cue not in edit.before.rows
            for kind, path in filter_refs(cue)
            if path and not path.startswith('#index:') and path not in saved[kind]}


def working_palettes(base, available, rows):
    if base.characters == available.characters and base.weapons == available.weapons:
        return available
    # A palette addition unrelated to any cue must not dirty every cue or
    # force a new acknowledgement before an independent scenario save.
    refs = set(ref for cue in rows for ref in filter_refs(cue))
    return replace(available,
                   characters=base.characters + tuple(name for name in available.characters
                                    if name not in base.characters and ('character', name) in refs),
                   weapons=base.weapons + tuple(name for name in available.weapons
                                    if name not in base.weapons and ('weapon', name) in refs))


def tasks_for(row,kind): return block(row,'tasks') if kind=='QUICK' else block(tag_struct(row,'distribution'),'tasks')


def catalog(doc, identities=None, *, template_names=None):
    root=doc.tag.root();objects=block(root,'ai objectives');names=tuple(value(o,'name') for o in objects)
    chars=palette(doc,'character palette','reference');weapons=palette(doc,'weapon palette','name')
    rows=[]
    for kind,(name,_,_) in BLOCKS.items():
        previous=[r for r in identities.rows if r.kind==kind] if identities else []
        for i,row in enumerate(block(root,name)):
            links=[]
            for t in tasks_for(row,kind):
                oi=value(t,'objective');ts=tuple(value(t,'name') for t in block(objects[oi],'tasks')) if 0<=oi<len(objects) else ()
                links.append((named(names,oi),named(ts,value(t,'task'))))
            if kind=='QUICK':
                settings=dict(template=value(row,'template'),character=named(chars,value(row,'character')),weapon=named(weapons,value(row,'weapon')))
            else:
                settings=dict(distribution=read_struct(tag_struct(tag_struct(row,'distribution'),'distribution')),payload=read_struct(tag_struct(row,'payload')))
                for r in settings['distribution']['characters']: r['character']=named(chars,r['character'])
                for r in settings['distribution']['weapons']: r['weapon']=named(weapons,r['weapon'])
            rows.append(Cue(previous[i].uid if i<len(previous) else f'{kind}:{i}',kind,value(row,'name'),
                tuple(value(row,'position').to_array()),(value(row,'facing').yaw,value(row,'facing').pitch),value(row,'roll'),
                value(row,'reference frame'),value(row,'structure bsp'),value(row,'editor folder'),
                row.field('flags').get_flag('not initially placed' if kind == 'FULL' else "don't distribute to children"),
                tuple(links),packed(settings)))
    folders = editor_folder_table(doc)
    cat=Catalog('',tuple(rows),task_names(doc),chars,weapons,palette(doc,'structure bsps','structure bsp'),
                templates(doc.tags_root) if template_names is None else template_names,tuple(name for _, name in folders),
                tuple(parent for parent, _ in folders), tuple(f.pack().hex() for f in scenario_reference_frames.catalog(doc)))
    return replace(cat,revision=sha256(repr(values(cat)).encode()).hexdigest())


def read(path,root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(),ScenarioDocument(path,tags_root=root,game='reach',must_exist=True) as doc: return catalog(doc)


def default_settings(kind, payload='stimulus'):
    if kind=='QUICK': return packed(dict(template='long_vision',character='',weapon=''))
    data=dict(distribution={k:[] for k in ('radius','probability','characters','weapons')},payload={k:[] for k in PAYLOADS})
    defaults={'firing points':{'radius':2.},'stimulus':{'stimulus type':'long_vision'},'script':{'script function name':''},
        'combat sync action':{'sync action group name':'','cooldown':0.},'combat cue':{'position':[0.,0.,0.],
        'reference frame':-1,'structure bsp':-1,'flags':[],'posture flags':[],'area':-1,'cluster index':-1,'bsp index':-1,
        'sector index':-1,'normal':[0.,0.],'facing':0.,'preference':'low'}}
    data['payload'][payload]=[defaults[payload]]
    return packed(data)


def validate(edit, actual, *, available=None):
    if edit.before.revision!=actual.revision or values(edit.before)!=values(actual): raise ValueError('AI cues changed outside Blender. Reload cue editing.')
    available=available or actual;ids=set()
    if len(edit.after.rows)>256: raise ValueError('Reach supports at most 256 generated cues.')
    if len({c.uid for c in edit.after.rows})!=len(edit.after.rows):raise ValueError('Duplicate cue identity. Use Duplicate in the AI Cue inspector.')
    for c in edit.after.rows:
        if not c.uid or c.uid in ids or c.kind not in BLOCKS: raise ValueError('Invalid or duplicate cue identity.')
        ids.add(c.uid)
        if sum(r.name.casefold()==c.name.casefold() for r in edit.after.rows)>max(1,sum(r.name.casefold()==c.name.casefold() for r in edit.before.rows)):
            raise ValueError('Cue names must be unique.')
        old=next((r for r in edit.before.rows if r.uid==c.uid),None)
        if old==c: continue
        if c.folder >= 0 and (old is None or old.folder != c.folder):
            if (edit.after.folder_parents is None or actual.folder_parents is None or
                    folder_chain(edit.after.folder_table, c.folder) != folder_chain(actual.folder_table, c.folder)):
                raise ValueError('The AI cue editor folder changed. Choose its folder again.')
        if old is None or old.tasks != c.tasks:
            if len(set(c.tasks))!=len(c.tasks) or len(c.tasks)>16: raise ValueError('Use distinct cue task assignments (maximum 16).')
            for pair in c.tasks:
                if available.tasks.count(pair)!=1 and (not old or pair not in old.tasks): raise ValueError('Choose an existing, uniquely named objective and task.')
        if old and replace(old, folder=c.folder, tasks=c.tasks) == c:
            if c.folder < -1:
                raise ValueError('Choose a valid cue editor folder.')
            continue
        if old and old.kind!=c.kind: raise ValueError('Duplicate a cue to create a different cue type.')
        if old and old.frame != -1:
            frame_identity(edit.before, old.frame, actual.frames)
        if c.frame != -1:
            frame_identity(edit.after, c.frame, actual.frames)
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,126}',c.name): raise ValueError('Use a unique cue name with letters, digits and underscores.')
        if len(c.position)!=3 or len(c.facing)!=2 or not all(isfinite(v) and abs(v)<1e8 for v in (*c.position,*c.facing,c.roll)): raise ValueError('Invalid cue transform.')
        if not -1<=c.bsp<len(actual.bsps) or not -1<=c.folder<len(actual.folders): raise ValueError('Choose a valid cue BSP or editor folder.')
        data=json.loads(c.settings)
        def finite(item):
            if isinstance(item,dict): return all(finite(v) for v in item.values())
            if isinstance(item,list): return all(finite(v) for v in item)
            return not isinstance(item,float) or isfinite(item) and abs(item)<1e8
        if not finite(data): raise ValueError('Cue settings must be finite.')
        if c.kind=='QUICK':
            if data['template'] not in available.templates: raise ValueError('Choose a template from this project’s AI globals.')
            resolve(data['character'],available.characters,'Character');resolve(data['weapon'],available.weapons,'Weapon')
        else:
            payload=data['payload'];distribution=data['distribution']
            if sum(bool(v) for v in payload.values())!=1 or any(len(v)>1 for v in payload.values()): raise ValueError('A full cue needs exactly one payload.')
            for name,entries in distribution.items():
                if len(entries)>(8 if name in {'characters','weapons'} else 1): raise ValueError('Too many cue distribution filters.')
            for r in distribution['radius']:
                if r['radius']<0 or not 0<=r['travel time (ticks)']<=32767: raise ValueError('Use a nonnegative distribution radius and travel time.')
            for r in distribution['probability']:
                if not 0<=r['chance per second']<=1: raise ValueError('Cue probability must be between zero and one.')
            for r in distribution['characters']:resolve(r['character'],available.characters,'Character')
            for r in distribution['weapons']:resolve(r['weapon'],available.weapons,'Weapon')
            for r in payload['firing points']:
                if r['radius']<=0: raise ValueError('Firing-point cue radius must be positive.')
            for r in payload['combat sync action']:
                if r['cooldown']<0: raise ValueError('Cue cooldown cannot be negative.')


def frame_identity(catalog, index, current):
    pending = draft_frame(index)
    if pending is not None:
        return pending
    if (catalog.frames is None or current is None or not 0 <= index < min(len(catalog.frames), len(current))
            or catalog.frames[index] != current[index]):
        raise ValueError('The cue reference frame changed. Reload AI Placements before editing this attachment.')
    frame = scenario_reference_frames.Frame.decode(bytes.fromhex(current[index]))
    frame.validate_new()
    return frame


def resolve_node_frames(doc, desired):
    pending = {cue.frame: frame for cue in desired.rows if (frame := draft_frame(cue.frame)) is not None}
    if not pending:
        return desired
    scenario_reference_frames.validate_placement_nodes(doc, pending.values())
    current = scenario_reference_frames.catalog(doc)
    additions = tuple(frame for frame in pending.values() if frame not in current)
    table = scenario_reference_frames.write_tail(doc, current, current + additions) if additions else current
    slots = {index: table.index(frame) for index, frame in pending.items()}
    return replace(desired, rows=tuple(replace(cue, frame=slots[cue.frame]) if cue.frame in slots else cue
                                       for cue in desired.rows), frames=tuple(frame.pack().hex() for frame in table))


def changed_task_links(cues, before, after):
    if before == after:
        return set()
    linked = {assignment for cue in cues for assignment in cue.tasks}
    if not linked:
        return set()
    from .scenario_objective_structure import maps
    objectives, tasks = maps(after)
    changed = set()
    for oi, objective in enumerate(before):
        name = objective['name']
        target_names = {task for owner, task in linked if owner == name}
        if not target_names:
            continue
        owner_changed = objectives.get(oi) != oi or after[oi]['name'] != name
        for ti, task in enumerate(objective['tasks']):
            label = task['fields']['tag_name']
            if label in target_names and (owner_changed or tasks[oi].get(ti) != ti or after[oi]['tasks'][ti]['fields']['tag_name'] != label):
                changed.add((name, label))
    return changed


def task_links_changed(cues, before, after):
    return bool(changed_task_links(cues, before, after))


def remap_tasks(edit, before, after):
    """Preserve references when the objective editor renames/reorders slots."""
    changes={}
    for oi,obj in enumerate(before):
        for ti,task in enumerate(obj['tasks']):
            old=(obj['name'],task['fields']['tag_name']);new=None
            if oi<len(after) and not after[oi].get('deleted') and ti<len(after[oi]['tasks']) and not after[oi]['tasks'][ti].get('deleted'):
                new=(after[oi]['name'],after[oi]['tasks'][ti]['fields']['tag_name'])
            changes[old]=new
    rows=[]
    for c in edit.after.rows:
        old=next((r for r in edit.before.rows if r.uid==c.uid),None);links=[]
        for pair in c.tasks:
            new=changes.get(pair,pair) if old and pair in old.tasks and (c.uid, pair) not in edit.resolved_tasks else pair
            if new is None: raise ValueError('Remove this cue’s task assignment before deleting its objective or task.')
            if new not in links:
                links.append(new)
        rows.append(replace(c,tasks=tuple(links)))
    return replace(edit, after=replace(edit.after,rows=tuple(rows)))


def guard_names(doc,edit):
    from . import scenario_patrols as patrols,scenario_script_point_sources as sources
    surviving={c.name for c in edit.after.rows}
    renamed={c.name.casefold():None for c in edit.before.rows if c.name not in surviving}
    if renamed:
        sources.stage_renames(doc,renamed,reference_type='AI cue',positions=SCRIPT_POSITIONS)
        try: patrols.check_compiled_names(doc,renamed)
        except ValueError as exc: raise ValueError(str(exc).replace('patrol','cue')) from exc


def assignments_only(edit):
    """Changing a folder or a task link needs no new geometry or cue definition."""
    return (len(edit.before.rows) == len(edit.after.rows)
            and all(replace(old, folder=new.folder, tasks=new.tasks) == new for old, new in zip(edit.before.rows, edit.after.rows)))


def pose(cue):
    return cue.frame, cue.bsp, cue.position, cue.facing, cue.roll


def distribution_changes(old, new):
    """Return fields editable in place, or None if template or payload expansion is needed."""
    if old.settings == new.settings:
        return ()
    before, after = json.loads(old.settings), json.loads(new.settings)
    if old.kind == 'FULL':
        if before.get('payload') != after.get('payload'):
            return None
        before, after = before['distribution'].copy(), after['distribution'].copy()
    keys = ('character', 'weapon') if old.kind == 'QUICK' else ('characters', 'weapons', 'radius', 'probability')
    changed = tuple(k for k in keys if before.pop(k) != after.pop(k))
    return changed if before == after else None


def direct_edits_only(edit):
    """These edits can update the matching generated cue in place."""
    if len(edit.before.rows) != len(edit.after.rows):
        return False
    return all(old.uid == new.uid and old.kind == new.kind and old.name == new.name
               and distribution_changes(old, new) is not None for old, new in zip(edit.before.rows, edit.after.rows))


def set_filters(rows, field, desired, previous=()):
    # Reuse matching records, including unnamed flags and padding. Shipped
    # generated filters can have different opaque values than the source.
    from collections import defaultdict, deque
    original = defaultdict(deque)
    for i, row in enumerate(rows):
        original[value(row, field)].append(rows.snapshot(i))
    authored = defaultdict(deque)
    for entry in previous:
        authored[entry[field]].append(entry)
    rows.clear()
    for values in desired:
        slot = values[field]
        records = original[slot]
        prior = authored[slot].popleft() if authored[slot] else None
        if records:
            index = rows.paste(len(rows), records.popleft())
            if prior is not None:
                values = {k: v for k, v in values.items() if prior.get(k) != v}
        else:
            index = rows.add()
        write_struct(rows[index], values)


def write_filters(row, definition, cue, changed, available):
    data = json.loads(cue.settings)
    dest = tag_struct(tag_struct(definition, 'distribution'), 'distribution')
    for key in changed:
        field = key.rstrip('s')
        palette = available.characters if field == 'character' else available.weapons
        if cue.kind == 'QUICK':
            slot = resolve(data[field], palette, field.title())
            row.field(field).set(slot)
            entry = {field: slot}
            if field == 'character':
                entry['flags'] = ["don't distribute to children"] if cue.flag else []
            set_filters(block(dest, field + 's'), field, [entry] if slot >= 0 else [])
        else:
            filters = data['distribution'][key]
            for entry in filters:
                entry[field] = resolve(entry[field], palette, field.title())
            source = tag_struct(tag_struct(row, 'distribution'), 'distribution')
            rows = block(source, key)
            prior = [read_struct(record) for record in rows]
            set_filters(rows, field, filters, prior)
            set_filters(block(dest, key), field, filters, prior)


def write_limits(row, definition, old, new, changed):
    before = json.loads(old.settings)['distribution']
    after = json.loads(new.settings)['distribution']
    for record in (row, definition):
        distribution = tag_struct(tag_struct(record, 'distribution'), 'distribution')
        for key in changed:
            rows = block(distribution, key)
            if len(rows) > 1:
                raise ValueError(f'The {key} limit on {new.name} has multiple records. Reload cue editing.')
            if not after[key]:
                rows.clear()
            elif not len(rows):
                write_struct(rows[rows.add()], after[key][0])
            else:
                previous = before[key][0] if before[key] else {}
                write_struct(rows[0], {k: v for k, v in after[key][0].items() if previous.get(k) != v})


def write_flags(row, definition, cue):
    if cue.kind == 'FULL':
        for record in (row, definition):
            record.field('flags').set_flag('not initially placed', cue.flag)
    else:
        row.field('flags').set_flag("don't distribute to children", cue.flag)
        distribution = tag_struct(tag_struct(definition, 'distribution'), 'distribution')
        for character in block(distribution, 'characters'):
            character.field('flags').set_flag("don't distribute to children", cue.flag)


def write_pose(row, cue, *, generated=False):
    set_position(row, 'position', cue.position)
    field = row.field('facing (yaw, pitch)' if generated else 'facing')
    field.set(type(field.value)(*cue.facing))
    for name, data in (('reference frame', cue.frame), ('structure bsp', cue.bsp), ('roll', cue.roll)):
        row.field(name).set(data)


def source_definitions(doc, catalog):
    """Associate shipped generated data with its source even when row orders differ."""
    from collections import Counter
    root = doc.tag.root()
    generated = block(root, 'actual cues')
    sources = []
    for kind, (name, _, _) in BLOCKS.items():
        cues = (c for c in catalog.rows if c.kind == kind)
        for cue, row in zip(cues, block(root, name), strict=True):
            sources.append((cue, row, value(row, 'cue definition index')))
    counts = Counter(index for _, _, index in sources)
    for cue, row, index in sources:
        definition = None
        if 0 <= index < len(generated) and counts[index] == 1:
            candidate = generated[index]
            if value(candidate, 'name') == cue.name and bool(value(candidate, 'quick cue')) == (cue.kind == 'QUICK'):
                definition = candidate
        yield cue, row, index, definition


def set_task_links(rows, links):
    if tuple((value(row,'objective'), value(row,'task')) for row in rows) != links:
        rows.clear()
        for oi, ti in links:
            row = rows[rows.add()]
            row.field('objective').set(oi)
            row.field('task').set(ti)


def task_selectors(doc, tasks):
    if not tasks:
        return ()
    objectives = block(doc.tag.root(), 'ai objectives')
    names = tuple(value(row, 'name') for row in objectives)
    result = []
    for owner, task in tasks:
        oi = resolve(owner, names, 'Objective')
        children = tuple(value(t, 'name') for t in block(objectives[oi], 'tasks')) if oi >= 0 else ()
        result.append((oi, resolve(task, children, 'Task')))
    return tuple(result)


def check_retired_tasks(doc, owners, tasks):
    """Protect cue assignments even when the cue inspector has never been opened."""
    if -1 not in owners.values() and all(-1 not in indices.values() for indices in tasks.values()):
        return
    for kind, (name, _, _) in BLOCKS.items():
        for cue in block(doc.tag.root(), name):
            for link in tasks_for(cue, kind):
                oi, ti = value(link, 'objective'), value(link, 'task')
                if oi >= 0 and (owners.get(oi) == -1 or ti >= 0 and tasks.get(oi, {}).get(ti) == -1):
                    raise ValueError(f'Remove or reassign the task on AI cue {value(cue, "name")} before deleting it.')


def assignment_selectors(doc, old, new, affected):
    if old.tasks != new.tasks or not affected.isdisjoint(old.tasks):
        return task_selectors(doc, new.tasks)
    return None


def combat_location(doc, bindings, cue):
    location = bindings['combat'][cue.uid]
    identity = bindings.get('ground_frames', {}).get(cue.uid)
    if identity is None:
        return location
    table = tuple(frame.pack().hex() for frame in scenario_reference_frames.catalog(doc))
    if identity not in table:
        raise ValueError(f'The ground reference frame for {cue.name} is missing from the scenario. Check its moving surface before saving.')
    return {**location, 'reference frame': table.index(identity)}


def write_assignments(row, old, new, selectors, *, generated=False):
    if old.folder != new.folder:
        row.field('editor folder').set(new.folder)
    if selectors is not None:
        set_task_links(tasks_for(row, 'FULL' if generated else new.kind), selectors)
        if generated and new.kind == 'QUICK' and bool(old.tasks) != bool(new.tasks):
            row.field('flags').set_flag('not initially placed', not new.tasks)


def stage_placements(doc, edit, actual, objective_change, affected_links, bindings):
    desired = edit.after if not objective_change else remap_tasks(edit, *objective_change).after
    by_uid = {c.uid: c for c in desired.rows}
    count = 0
    palettes = None
    for old, row, index, definition in source_definitions(doc, edit.before):
        new = by_uid[old.uid]
        selectors = assignment_selectors(doc, old, new, affected_links)
        moved = pose(old) != pose(new)
        changed = distribution_changes(old, new)
        flags_changed = old.flag != new.flag
        if not moved and not changed and not flags_changed and old.folder == new.folder and selectors is None:
            continue
        if definition is None and index != -1:
            raise ValueError(f'The generated definition for {old.name} does not match its source. Reload cue editing.')
        if definition is None and (moved or changed or flags_changed):
            raise ValueError(f'The generated cue {old.name} is missing. Rebuild its definitions before editing.')
        filters = tuple(key for key in changed if key not in ('radius', 'probability'))
        if filters:
            if palettes is None:
                palettes = replace(actual, characters=palette(doc,'character palette','reference'), weapons=palette(doc,'weapon palette','name'))
            write_filters(row, definition, new, filters, palettes)
        limits = tuple(key for key in changed if key in ('radius', 'probability'))
        if limits:
            write_limits(row, definition, old, new, limits)
        if flags_changed:
            write_flags(row, definition, new)
        if moved:
            combat = block(tag_struct(definition, 'payload'), 'combat cue')
            if len(combat):
                location = combat_location(doc, bindings, new) if bindings and new.uid in bindings['combat'] else None
                if (location is None or (old.frame >= 0 or new.frame >= 0)
                        and new.uid in bindings.get('unresolved', ())):
                    raise ValueError(f'Connect Sapien Live View to resolve the combat location for {new.name} before saving.')
                write_struct(combat[0], location)
                if new.kind == 'FULL':
                    write_struct(block(tag_struct(row, 'payload'), 'combat cue')[0], location)
            write_pose(row, new)
            write_pose(definition, new, generated=True)
        write_assignments(row, old, new, selectors)
        if definition is not None:
            write_assignments(definition, old, new, selectors, generated=True)
        count += 1
    return Saved(catalog(doc, desired, template_names=actual.templates), count)


def stage(doc, edit, bindings=None, *, baseline=None, objective_change=None, preparing=False, available=None):
    if edit is None:return None
    affected_links = changed_task_links(edit.before.rows, *objective_change) if objective_change else set()
    if not preparing and edit.before.rows == edit.after.rows and not affected_links:
        # Sapien's generated cue data can contain bindings that a rebuild
        # cannot reproduce. Keep it byte-for-byte through unrelated saves.
        return None
    actual=baseline or catalog(doc,template_names=edit.before.templates)
    validate(edit,actual,available=available)
    if not preparing:
        from .scenario_tag_references import check_tag
        for kind, path in sorted(added_filters(edit, actual)):
            check_tag(doc, path + '.' + kind, '.' + kind, 'char' if kind == 'character' else 'weap', kind)
    if baseline:
        # Another writer may have staged reference frames in the same save.
        current = None
        for cue in edit.after.rows:
            if cue.frame >= 0 and cue not in edit.before.rows:
                if current is None:
                    current = tuple(f.pack().hex() for f in scenario_reference_frames.catalog(doc))
                frame_identity(edit.after, cue.frame, current)
    if restriction:=authoring_restriction(doc):raise ValueError(restriction)
    if bindings is not None and bindings['values'] != values(edit.after):
        raise ValueError('AI cues are still syncing. Save again when ready.')
    desired = resolve_node_frames(doc, edit.after)
    if desired is not edit.after:
        edit = replace(edit, after=desired)
    if not preparing and direct_edits_only(edit):
        # A valid live rebuild can supply a generated row missing from disk.
        # Keep the existing definition order and untouched fields whenever
        # every moved cue already has its matching generated definition.
        changed = {old.uid for old, new in zip(edit.before.rows, edit.after.rows)
                   if pose(old) != pose(new) or old.settings != new.settings or old.flag != new.flag}
        if (not bindings or not changed or all(definition is not None for old, _, _, definition
                in source_definitions(doc, edit.before) if old.uid in changed)):
            return stage_placements(doc, edit, actual, objective_change, affected_links, bindings)
    guard_names(doc,edit)
    scripts={value(r,'name') for r in block(doc.tag.root(),'scripts')}
    for cue in edit.after.rows:
        if cue.kind!='FULL' or cue in edit.before.rows:continue
        for payload in json.loads(cue.settings)['payload']['script']:
            if payload['script function name'] not in scripts:raise ValueError('Choose a compiled script function for this cue. Compile scripts separately before assigning it.')
    if objective_change:edit=remap_tasks(edit,*objective_change)
    if values(edit.before)!=values(edit.after) and not preparing and bindings is None:raise ValueError('Connect Sapien Live View to rebuild AI cues before saving.')
    names=available if preparing and available is not None else catalog(doc,template_names=actual.templates)
    retained = {}
    if not preparing:
        generated = block(doc.tag.root(), 'actual cues')
        desired = {c.uid: c for c in edit.after.rows}
        for old, _, index, definition in source_definitions(doc, edit.before):
            new = desired.get(old.uid)
            if definition is not None and new is not None and replace(old, folder=new.folder, tasks=new.tasks) == new:
                retained[old.uid] = generated.snapshot(index), old, assignment_selectors(doc, old, new, affected_links)
    for kind,(name,_,_) in BLOCKS.items():
        rows=block(doc.tag.root(),name);old={c.uid:rows.snapshot(i) for i,c in enumerate(r for r in edit.before.rows if r.kind==kind)}
        rows.clear()
        for c in (r for r in edit.after.rows if r.kind==kind):
            row=rows[rows.paste(len(rows),old[c.uid]) if c.uid in old else rows.add()]
            if c.uid in retained:
                _, original_cue, selectors = retained[c.uid]
                write_assignments(row, original_cue, c, selectors)
                continue
            for n,v in (('name',c.name),('reference frame',c.frame),('structure bsp',c.bsp),('editor folder',c.folder),('roll',c.roll)):row.field(n).set(v)
            row.field('flags').set_flag('not initially placed' if kind=='FULL' else "don't distribute to children",c.flag)
            set_position(row,'position',c.position);row.field('facing').set(type(value(row,'facing'))(*c.facing))
            set_task_links(tasks_for(row,kind), task_selectors(doc, c.tasks))
            data=json.loads(c.settings)
            if kind=='QUICK':
                row.field('template').set(data['template']);row.field('character').set(resolve(data['character'],names.characters,'Character'));row.field('weapon').set(resolve(data['weapon'],names.weapons,'Weapon'))
            else:
                row.field('quick cue').set(0)
                for r in data['distribution']['characters']:r['character']=resolve(r['character'],names.characters,'Character')
                for r in data['distribution']['weapons']:r['weapon']=resolve(r['weapon'],names.weapons,'Weapon')
                write_struct(tag_struct(tag_struct(row,'distribution'),'distribution'),data['distribution']);write_struct(tag_struct(row,'payload'),data['payload'])
    if not preparing: generate(doc,edit.after,bindings,retained)
    count=sum(r not in edit.before.rows for r in edit.after.rows)+sum(r.uid not in {c.uid for c in edit.after.rows} for r in edit.before.rows)
    return Saved(catalog(doc,edit.after,template_names=actual.templates),count)


def generate(doc, cat, bindings, retained=None):
    """Mirror Reach's full/quick cue expansion; native bindings supply ground data."""
    from .backend import read_only_tags
    actual=block(doc.tag.root(),'actual cues');actual.clear()
    with read_only_tags(),ai_globals(doc.tags_root) as globals:
        templates={value(r,'name'):r for r in template_rows(globals)}
        for kind,(name,_,_) in BLOCKS.items():
            cues=[c for c in cat.rows if c.kind==kind]
            for c,row in zip(cues,block(doc.tag.root(),name)):
                if retained and c.uid in retained:
                    snapshot, old, selectors = retained[c.uid]
                    i = actual.paste(len(actual), snapshot)
                    write_assignments(actual[i], old, c, selectors, generated=True)
                    row.field('cue definition index').set(i)
                    continue
                i=actual.add();r=actual[i]
                _copy_struct(row,r,exclude=('payload','distribution','quick cue'))
                r.field('facing (yaw, pitch)').set(type(value(r,'facing (yaw, pitch)'))(*c.facing))
                r.field('quick cue').set(int(kind=='QUICK'));row.field('cue definition index').set(i)
                if kind=='FULL':
                    _copy_field(row.field('distribution'),r.field('distribution'));_copy_field(row.field('payload'),r.field('payload'))
                else:
                    distribution=tag_struct(r,'distribution');filters=tag_struct(distribution,'distribution')
                    _copy_field(row.field('tasks'),distribution.field('tasks'))
                    r.field('flags').set_flag('not initially placed',not c.tasks)
                    for field,dest in (('character','characters'),('weapon','weapons')):
                        index=value(row,field)
                        if index>=0:
                            rows=block(filters,dest);entry=rows[rows.add()];entry.field(field).set(index)
                            if field=='character':entry.field('flags').set_flag("don't distribute to children",c.flag)
                    template=templates[value(row,'template')]
                    for payload in ('firing points','stimulus','combat cue'):_copy_field(template.field(payload),tag_struct(r,'payload').field(payload))
                combat=block(tag_struct(r,'payload'),'combat cue')
                if len(combat):
                    if bindings is None or c.uid not in bindings['combat']:raise ValueError('This combat cue needs a live ground binding before saving.')
                    location = combat_location(doc, bindings, c)
                    write_struct(combat[0],location)
                    if kind=='FULL':
                        # Sapien expands authored full cues again on load. Keep
                        # their derived location valid as well as the generated
                        # copy, including its visibility cluster.
                        write_struct(block(tag_struct(row,'payload'),'combat cue')[0],location)
