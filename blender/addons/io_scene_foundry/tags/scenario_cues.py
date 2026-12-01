"""Reach authored AI cues, named task links and generated runtime definitions."""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re

from .scenario_ai import block, value, struct as tag_struct, authoring_restriction
from .scenario_navigation import set_position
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


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int


def packed(data): return json.dumps(data, sort_keys=True, separators=(',', ':'))
def encode(cat): return json.dumps(asdict(cat))
def decode(text):
    data = json.loads(text)
    rows = tuple(Cue(**dict(r, position=tuple(r['position']), facing=tuple(r['facing']), tasks=tuple(map(tuple,r['tasks'])))) for r in data['rows'])
    return Catalog(data['revision'], rows, tuple(map(tuple,data['tasks'])), *(tuple(data[k]) for k in ('characters','weapons','bsps','templates','folders')))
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
        if ref is None: raise ValueError('This project has no AI globals for cue templates.')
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
                bool(value(row,'flags')),tuple(links),packed(settings)))
    cat=Catalog('',tuple(rows),task_names(doc),chars,weapons,palette(doc,'structure bsps','structure bsp'),
                templates(doc.tags_root) if template_names is None else template_names,tuple(value(r,'name') for r in block(root,'editor folders')))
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
        if old and old.kind!=c.kind: raise ValueError('Duplicate a cue to create a different cue type.')
        if c.frame!=-1 or old and old.frame!=-1: raise ValueError('Attached cues are read-only; use a world-space cue.')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,126}',c.name): raise ValueError('Use a unique cue name with letters, digits and underscores.')
        if len(c.position)!=3 or len(c.facing)!=2 or not all(isfinite(v) and abs(v)<1e8 for v in (*c.position,*c.facing,c.roll)): raise ValueError('Invalid cue transform.')
        if not -1<=c.bsp<len(actual.bsps) or not -1<=c.folder<len(actual.folders): raise ValueError('Choose a valid cue BSP or editor folder.')
        if len(set(c.tasks))!=len(c.tasks) or len(c.tasks)>16: raise ValueError('Use distinct cue task assignments (maximum 16).')
        for pair in c.tasks:
            if available.tasks.count(pair)!=1 and (not old or pair not in old.tasks): raise ValueError('Choose an existing, uniquely named objective and task.')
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
            new=changes.get(pair,pair) if old and pair in old.tasks else pair
            if new is None: raise ValueError('Remove this cue’s task assignment before deleting its objective or task.')
            links.append(new)
        rows.append(replace(c,tasks=tuple(links)))
    return Edit(edit.before,replace(edit.after,rows=tuple(rows)))


def guard_names(doc,edit):
    from . import scenario_patrols as patrols,scenario_script_point_sources as sources
    surviving={c.name for c in edit.after.rows}
    renamed={c.name.casefold():None for c in edit.before.rows if c.name not in surviving}
    if renamed:
        sources.stage_renames(doc,renamed,reference_type='AI cue',positions=SCRIPT_POSITIONS)
        try: patrols.check_compiled_names(doc,renamed)
        except ValueError as exc: raise ValueError(str(exc).replace('patrol','cue')) from exc


def stage(doc, edit, bindings=None, *, baseline=None, objective_change=None, preparing=False, available=None):
    if edit is None:return None
    actual=baseline or catalog(doc,template_names=edit.before.templates)
    validate(edit,actual,available=available)
    if restriction:=authoring_restriction(doc):raise ValueError(restriction)
    guard_names(doc,edit)
    scripts={value(r,'name') for r in block(doc.tag.root(),'scripts')}
    for cue in edit.after.rows:
        if cue.kind!='FULL' or cue in edit.before.rows:continue
        for payload in json.loads(cue.settings)['payload']['script']:
            if payload['script function name'] not in scripts:raise ValueError('Choose a compiled script function for this cue. Compile scripts separately before assigning it.')
    original=edit
    if objective_change:edit=remap_tasks(edit,*objective_change)
    if bindings is not None and bindings['values']!=values(original.after):raise ValueError('AI cues are still syncing. Save again when ready.')
    if values(edit.before)!=values(edit.after) and not preparing and bindings is None:raise ValueError('Connect Sapien Live View to rebuild AI cues before saving.')
    names=available or catalog(doc,template_names=actual.templates)
    objectives=block(doc.tag.root(),'ai objectives');onames=tuple(value(o,'name') for o in objectives)
    for kind,(name,_,_) in BLOCKS.items():
        rows=block(doc.tag.root(),name);old={c.uid:rows.snapshot(i) for i,c in enumerate(r for r in edit.before.rows if r.kind==kind)}
        rows.clear()
        for c in (r for r in edit.after.rows if r.kind==kind):
            row=rows[rows.paste(len(rows),old[c.uid]) if c.uid in old else rows.add()]
            for n,v in (('name',c.name),('reference frame',c.frame),('structure bsp',c.bsp),('editor folder',c.folder),('roll',c.roll)):row.field(n).set(v)
            row.field('flags').set_flag('not initially placed' if kind=='FULL' else "don't distribute to children",c.flag)
            set_position(row,'position',c.position);row.field('facing').set(type(value(row,'facing'))(*c.facing))
            links=tasks_for(row,kind);links.clear()
            for oname,tname in c.tasks:
                oi=resolve(oname,onames,'Objective');tnames=tuple(value(t,'name') for t in block(objectives[oi],'tasks')) if oi>=0 else ()
                r=links[links.add()];r.field('objective').set(oi);r.field('task').set(resolve(tname,tnames,'Task'))
            data=json.loads(c.settings)
            if kind=='QUICK':
                row.field('template').set(data['template']);row.field('character').set(resolve(data['character'],names.characters,'Character'));row.field('weapon').set(resolve(data['weapon'],names.weapons,'Weapon'))
            else:
                row.field('quick cue').set(0)
                for r in data['distribution']['characters']:r['character']=resolve(r['character'],names.characters,'Character')
                for r in data['distribution']['weapons']:r['weapon']=resolve(r['weapon'],names.weapons,'Weapon')
                write_struct(tag_struct(tag_struct(row,'distribution'),'distribution'),data['distribution']);write_struct(tag_struct(row,'payload'),data['payload'])
    if not preparing: generate(doc,edit.after,bindings)
    count=sum(r not in edit.before.rows for r in edit.after.rows)+sum(r.uid not in {c.uid for c in edit.after.rows} for r in edit.before.rows)
    return Saved(catalog(doc,edit.after,template_names=actual.templates),count)


def generate(doc, cat, bindings):
    """Mirror Reach's full/quick cue expansion; native bindings supply ground data."""
    from .backend import read_only_tags
    actual=block(doc.tag.root(),'actual cues');actual.clear()
    with read_only_tags(),ai_globals(doc.tags_root) as globals:
        templates={value(r,'name'):r for r in template_rows(globals)}
        for kind,(name,_,_) in BLOCKS.items():
            cues=[c for c in cat.rows if c.kind==kind]
            for c,row in zip(cues,block(doc.tag.root(),name)):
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
                    write_struct(combat[0],bindings['combat'][c.uid])
                    if kind=='FULL':
                        # Sapien expands authored full cues again on load. Keep
                        # their derived location valid as well as the generated
                        # copy, including its visibility cluster.
                        write_struct(block(tag_struct(row,'payload'),'combat cue')[0],bindings['combat'][c.uid])
