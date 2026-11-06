"""Read-only, native-path identities for authored AI groups and spawn anchors."""
from dataclasses import dataclass, field
import json
from pathlib import Path

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_objects import supports_child_scenarios


def block(row,name):
    f=row.field(name)
    return f.as_block() if f is not None else ()


def struct(row,name):
    f=row.field(name)
    return f.as_struct() if f is not None else None


def value(row,name,default=None):
    if row is None:return default
    f=row.field(name)
    if f is None:return default
    return f.value


def identity(source,path):
    return source.replace('\\','/').casefold()+':'+json.dumps(path,separators=(',',':'))


@dataclass(frozen=True)
class Group:
    id: str
    source: str
    path: tuple
    kind: str
    name: str
    parent: str = ''
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Spawn:
    id: str
    source: str
    path: tuple
    kind: str
    name: str
    group: str
    position: tuple
    rotation: tuple
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Catalog:
    game: str
    source: str
    groups: tuple
    spawns: tuple


def metadata(row):
    result={}
    for name in ('team','team index','parent','platoon','initial zone','initial objective','initial task',
                 'normal diff count','insane diff count','character type','actor type','vehicle type',
                 'initial weapon','initial secondary weapon','initial equipment','seat type','cell',
                 'structure bsp','reference frame','formation','actor variant name','vehicle variant name',
                 'placement script','Placement script','initial movement distance','initial movement mode'):
        f=row.field(name)
        if f is None or f.type_name in {'block','struct'}:continue
        v=f.value
        if isinstance(v,(str,int,float,bool)):result[name]=v
    return result


def relation(index,count,label):
    if index < -1 or index >= count:
        return {'assignment_issue':f'{label} index {index} is outside the source block ({count} entries)'}
    return {}


def read_document(doc):
    groups,spawns=[],[];root=doc.tag.root();source=doc.path
    def group(path,kind,row,parent='',extra=None):
        name=str(value(row,'name','') or '') if row is not None else ''
        name=name or f'{kind.title()} {path[-1][1]+1}'
        data=metadata(row) if row is not None else {}
        data['native_name']=str(value(row,'name','') or '') if row is not None else ''
        data.update(extra or {})
        g=Group(identity(source,path),source,tuple(path),kind,name,parent,data);groups.append(g)
        return g
    def spawn(row,path,kind,parent,extra=None):
        pos=value(row,'position')
        if pos is None:raise ValueError(f'{source}: AI spawn has no position at {path}')
        position=tuple(pos.to_array())
        facing=value(row,'facing (yaw, pitch)',value(row,'facing',0.))
        yaw,pitch=(facing.yaw,facing.pitch) if hasattr(facing,'yaw') else (float(facing),0.)
        rotation=(yaw,pitch,float(value(row,'roll',0.)))
        data=metadata(row);data.update(extra or {})
        name=str(value(row,'name','') or f'{kind.title()} {path[-1][1]+1}')
        spawns.append(Spawn(identity(source,path),source,tuple(path),kind,name,parent,position,rotation,data))
    if doc.game=='halo1':
        for ei,encounter in enumerate(block(root,'encounters')):
            ep=(('encounters',ei),);eg=group(ep,'ENCOUNTER',encounter)
            platoons=[group((*ep,('platoons',i)),'PLATOON',row,eg.id) for i,row in enumerate(block(encounter,'platoons'))]
            for si,squad in enumerate(block(encounter,'squads')):
                pi=value(squad,'platoon',-1)
                parent=platoons[pi].id if 0<=pi<len(platoons) else eg.id
                path=(*ep,('squads',si));sg=group(path,'SQUAD',squad,parent,
                    {'encounter_index':ei,'squad_index':si,'platoon_index':pi,
                     **relation(pi,len(platoons),'Platoon')})
                for i,row in enumerate(block(squad,'starting locations')):
                    spawn(row,(*path,('starting locations',i)),'START',sg.id,
                          {'encounter_index':ei,'squad_index':si,'platoon_index':pi})
    else:
        raw_groups=block(root,'squad groups');group_ids=[identity(source,(('squad groups',i),)) for i in range(len(raw_groups))]
        for i,row in enumerate(raw_groups):
            parent=value(row,'parent',-1)
            group((('squad groups',i),),'SQUAD_GROUP',row,group_ids[parent] if 0<=parent<len(group_ids) else '',
                  relation(parent,len(group_ids),'Parent squad group'))
        for si,squad in enumerate(block(root,'squads')):
            parent=value(squad,'parent',-1);path=(('squads',si),)
            sg=group(path,'SQUAD',squad,group_ids[parent] if 0<=parent<len(group_ids) else '',
                     {'squad_index':si,**relation(parent,len(group_ids),'Parent squad group')})
            for i,row in enumerate(block(squad,'starting locations')):
                spawn(row,(*path,('starting locations',i)),'START',sg.id,{'squad_index':si})
            for fi,fireteam in enumerate(block(squad,'fire-teams')):
                fp=(*path,('fire-teams',fi));fg=group(fp,'FIRETEAM',fireteam,sg.id,{'squad_index':si,'fireteam_index':fi})
                for i,row in enumerate(block(fireteam,'starting locations')):
                    spawn(row,(*fp,('starting locations',i)),'START',fg.id,{'squad_index':si,'fireteam_index':fi})
            cells=[]
            for branch in ('designer','templated'):
                owner=struct(squad,branch)
                rows=block(owner,'cells') if owner is not None else ()
                if not len(rows):continue
                cells=[group((*path,(branch,-1),('cells',ci)),'CELL',cell,sg.id,
                             {'squad_index':si,'cell_index':ci,'definition':branch}) for ci,cell in enumerate(rows)]
                break
            for i,row in enumerate(block(squad,'spawn points')):
                ci=value(row,'cell',-1)
                owner=cells[ci].id if 0<=ci<len(cells) else sg.id
                spawn(row,(*path,('spawn points',i)),'SPAWN',owner,
                      {'squad_index':si,'cell_index':ci,**relation(ci,len(cells),'Cell')})
            for i,row in enumerate(block(squad,'spawn formations')):
                spawn(row,(*path,('spawn formations',i)),'FORMATION',sg.id,{'squad_index':si})
    # Validate the parent graph before Blender receives any collections.
    parents={g.id:g.parent for g in groups}
    for g in groups:
        seen=set();current=g.id
        while current:
            if current in seen:raise ValueError(f'{source}: AI group parent cycle')
            seen.add(current);current=parents.get(current,'')
    return groups,spawns


def read(tags_root,source,game):
    tags_root=Path(tags_root).resolve();groups=[];spawns=[];visited=set()
    def visit(path):
        full=(tags_root/path).resolve()
        if not full.is_relative_to(tags_root):raise ValueError('AI scenario references must stay inside the tags folder')
        if full in visited:return
        visited.add(full)
        with ScenarioDocument(full,tags_root=tags_root,game=game,must_exist=True) as doc:
            gs,ss=read_document(doc);groups.extend(gs);spawns.extend(ss)
            if supports_child_scenarios(game):
                for row in block(doc.tag.root(),'child scenarios'):
                    ref=doc.reference(row,'child scenario' if game=='halo1' else 'tag')
                    if ref is not None:visit(ref.RelativePathWithExtension)
    with read_only_tags():visit(source)
    return Catalog(game,str(source),tuple(groups),tuple(spawns))
