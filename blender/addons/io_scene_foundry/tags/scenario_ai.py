"""Native-path identities and Reach world-space AI spawn authoring."""
from dataclasses import dataclass, field
from hashlib import sha256
import json
from math import isclose, isfinite
from pathlib import Path
import re
import struct as binary

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_markers import block_fields, scenario_schema
from .scenario_objects import supports_child_scenarios


def valid_placement_name(name):
    # Shipped squads include names such as 1stbowl_elite. Keep new names
    # distinguishable from integer literals when used in unquoted source.
    return isinstance(name, str) and bool(re.fullmatch(r'[A-Za-z0-9_]{1,31}', name)) and not name.isdigit()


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
    revision: str = ''


@dataclass(frozen=True)
class Catalog:
    game: str
    source: str
    groups: tuple
    spawns: tuple
    tags_root: str = ''


@dataclass(frozen=True)
class SpawnEdit:
    spawn_id: str
    revision: str
    position: tuple
    rotation: tuple
    new_name: str | None = None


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


def reach_placement_targets(root):
    targets = [('GROUP', name) for group in block(root, 'squad groups') if (name := value(group, 'name'))]
    for squad in block(root, 'squads'):
        name = value(squad, 'name')
        if name:
            targets.append(('SQUAD', name))
            for kind, field in (('POINT', 'spawn points'), ('FORMATION', 'spawn formations')):
                targets.extend((kind, f'{name}/{start}') for row in block(squad, field)
                               if (start := value(row, 'name')))
    return tuple(targets)


def read_document(doc):
    groups,spawns=[],[];root=doc.tag.root();source=doc.path
    restriction = authoring_restriction(doc) if doc.game == 'reach' else ''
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
        revision = ''
        if doc.game == 'reach' and kind == 'SPAWN':
            if restriction:
                data['authoring_issue'] = restriction
            else:
                signature = (value(block(root, 'squads')[path[0][1]], 'name'), name, position, rotation, data)
                revision = sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
        spawns.append(Spawn(identity(source,path),source,tuple(path),kind,name,parent,position,rotation,data,revision))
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
    return Catalog(game,str(source),tuple(groups),tuple(spawns),str(tags_root))


def authoring_restriction(doc):
    if any(len(block(row, 'ai resources')) for row in block(doc.tag.root(), 'scenario resources')):
        return 'This scenario uses separate AI authoring tags.'
    return ''


def world_spawn(spawns, spawn_id):
    spawn = next((point for point in spawns if point.id == spawn_id), None)
    if spawn is None or spawn.kind != 'SPAWN' or spawn.metadata.get('reference frame', -1) != -1:
        raise ValueError('Choose a world-space Reach spawn point in an existing squad.')
    return spawn


def apply_spawn(tags_root, source, spawn_id, revision, position, rotation, new_name=None):
    """Patch one authored spawn, or append a copy within the same squad."""
    from .scenario_edits import save
    edit = SpawnEdit(spawn_id, revision, position, rotation, new_name)
    return save(source, tags_root, spawns=(edit,)).spawns[0]


def stage_spawns(doc, edits):
    restriction = authoring_restriction(doc)
    if restriction:
        raise ValueError(restriction)
    _, points = read_document(doc)
    indices = set()
    pending = []
    names = {}
    counts = {}
    definition = block_fields('reach', 'squads')['spawn points']['definition']
    limit = scenario_schema('reach')['blocks'][definition]['max_count']

    def rows(squad_index):
        return block(block(doc.tag.root(), 'squads')[squad_index], 'spawn points')

    for edit in edits:
        spawn = world_spawn(points, edit.spawn_id)
        if not edit.revision or edit.revision != spawn.revision:
            raise ValueError(f'{spawn.name} changed on disk. Reload it from the tag before applying.')
        try:
            coords = binary.unpack('<6f', binary.pack('<6f', *edit.position, *edit.rotation))
        except (OverflowError, binary.error) as exc:
            raise ValueError('Spawn transform is outside the supported range.') from exc
        if not all(map(isfinite, coords)):
            raise ValueError('Spawn transform must be finite.')
        squad_index, index = (step[1] for step in spawn.path)
        new_name = edit.new_name
        if new_name is not None:
            if not valid_placement_name(new_name):
                raise ValueError('Use up to 31 letters, digits or underscores, including a letter or underscore.')
            if squad_index not in names:
                squad_rows = rows(squad_index)
                names[squad_index] = {value(row, 'name', '').casefold() for row in squad_rows}
                squad = block(doc.tag.root(), 'squads')[squad_index]
                names[squad_index].update(value(row, 'name', '').casefold() for row in block(squad, 'spawn formations'))
                counts[squad_index] = len(squad_rows)
            if counts[squad_index] >= limit:
                raise ValueError('This squad has reached its spawn-point limit.')
            key = new_name.casefold()
            if key in names[squad_index]:
                raise ValueError(f'{new_name}: a starting point or formation already uses this name in the squad.')
            names[squad_index].add(key)
            counts[squad_index] += 1
        else:
            if spawn.id in indices:
                raise ValueError(f'{spawn.name}: multiple markers refer to this spawn. Use Duplicate Spawn at Cursor.')
            indices.add(spawn.id)
        changed = new_name is not None or any(not isclose(a, b, rel_tol=5e-7, abs_tol=1e-5)
                                              for a, b in zip(coords, (*spawn.position, *spawn.rotation)))
        pending.append((squad_index, index, new_name, coords, changed))

    saved = []
    for squad_index, index, new_name, coords, changed in pending:
        if new_name is not None:
            squad_rows = rows(squad_index)
            index = squad_rows.paste(len(squad_rows), squad_rows.snapshot(index))
            doc.required_field(rows(squad_index)[index], 'name').set(new_name)
        if changed:
            row = rows(squad_index)[index]
            position_field = doc.required_field(row, 'position')
            facing = doc.required_field(row, 'facing (yaw, pitch)')
            position_field.set(type(position_field.value)(*coords[:3]))
            facing.set(type(facing.value)(*coords[3:5]))
            doc.required_field(row, 'roll').set(coords[5])
        saved.append((identity(doc.path, (('squads', squad_index), ('spawn points', index))), changed))
    if any(changed for _, changed in saved):
        _, points = read_document(doc)
    by_id = {point.id: point for point in points}
    return tuple((by_id[key], changed) for key, changed in saved)
