"""Detached Reach AI definition blocks, using Sapien's native tag allocator."""
from copy import copy, deepcopy
from dataclasses import dataclass, field
import struct

from . import sapien_sync_native as native
from .sapien_objective_tree import PendingEdit
from .sapien_edit_status import UnsupportedEdit
from ..tags import scenario_ai_edits as edits
from ..tags.scenario_ai import block, struct as tag_struct


@dataclass
class Node:
    definition: str
    raw: bytearray
    children: dict = field(default_factory=dict)
    strings: dict = field(default_factory=dict)
    address: int = 0


def fields(layout, definition, prefix=(), offset=0):
    for name,at,size,spec in layout.fields(definition):
        path=(*prefix,name)
        if spec['type']=='struct':
            yield from fields(layout,spec['definition'],path,offset+at)
        elif size:
            if spec['type']=='array':
                array=layout.schema['arrays'][spec['definition']]
                # Navigation cluster occupancy is an inline integer bitvector.
                # Never copy an array containing native pointers as raw bytes.
                if any(s['type'] in {'block','struct','array','data','tag_reference','string_id'}
                       for _,_,_,s in layout.fields(array['struct'])):
                    raise UnsupportedEdit('Unsupported pointer array in this live AI definition')
            if spec['type'] in {'data','tag_reference'}:
                raise UnsupportedEdit('Unsupported data in this live AI definition')
            yield path,offset+at,size,spec


def tag_field(row, path):
    for name in path[:-1]:row=row.field(name).as_struct()
    return row.field(path[-1])


def read(owner, address, definition, guards):
    layout=owner.layout
    size=layout.schema['structs'][definition]['size']
    raw=owner.process.read(address,size)
    node=Node(definition,bytearray(raw),address=address)
    guards.extend((address+i,raw[i:i+64]) for i in range(0,size,64))
    for path,at,_,spec in fields(layout,definition):
        if spec['type']=='block':
            child=layout.child(spec)
            rows,more=owner.block(address+at,layout.schema['structs'][child]['size'],65536)
            guards.extend(more)
            node.children[path]=[read(owner,a,child,guards) for a in rows]
    return node


def from_tag(layout, row, definition):
    node=Node(definition,bytearray(row.raw))
    for path,at,_,spec in fields(layout,definition):
        f=tag_field(row,path)
        if spec['type']=='block':
            node.children[path]=[from_tag(layout,r,layout.child(spec)) for r in f.as_block()]
        elif spec['type']=='string_id':
            text=f.value or ''
            if text:node.strings[at]=text
            else:struct.pack_into('<I',node.raw,at,0)
    return node


def set_fields(layout, node, row, names):
    for path,at,size,spec in fields(layout,node.definition):
        if len(path)!=1 or path[0] not in names:continue
        if spec['type']=='string_id':node.strings[at]=row.field(path[0]).value or ''
        else:node.raw[at:at+size]=row.raw[at:at+size]


def intern_strings(process, strings, names, operations, deadline):
    scratch = process.sapien_sync_callback + native.SCRATCH + 0x800
    pending = list(dict.fromkeys(name for name in names if name not in strings))
    for start in range(0, len(pending), 12):
        batch = pending[start:start + 12]
        for i, name in enumerate(batch):
            if len(name) > 127 or not name.isascii() or '\0' in name:
                raise PendingEdit('Reach string IDs require at most 127 ASCII characters without embedded nulls.')
            process.write(scratch + i * 128, name.encode('ascii') + b'\0')
        values = operations([(4, scratch + i * 128, 0, 0, 0) for i in range(len(batch))], deadline)
        strings.update(zip(batch, values))


class Staging:
    def __init__(self, owner):
        self.owner=owner
        self.strings={'':0}
        self.origins={}
        self.origin_frames = {}
        self.documents={}
        self.remember(owner.model)
        self.documents[edits.encode(owner.model)]=owner.document.tag.write_to_bytes()

    def remember(self, state):
        o=self.owner
        groups,gg=o.block(o.root+0x38c,40,32768)
        squads,sg=o.block(o.root+0x398,108,32768)
        guards=gg+sg
        slots=o.slots.keys
        if len(groups)!=len(slots['groups']) or len(squads)!=len(slots['squads']):
            raise ValueError('Sapien AI structure changed outside Blender; reload Live View')
        self.physical={name:{key:read(o,at,definition,guards) for key,at in zip(slots[name],addresses)}
                       for name,addresses,definition in (('groups',groups,'squad_groups_block'),
                                                          ('squads',squads,'squads_block_struct'))}
        current={}
        for g in state['groups']:
            current[g['key']]=self.physical['groups'][g['key']]
        for s in state['squads']:
            node=current[s['key']]=self.physical['squads'][s['key']]
            for items,path in ((s['cells'],(s['branch'],'cells')), (s['points'],('spawn points',)),
                               (s.get('formations', ()), ('spawn formations',))):
                if len(items)!=len(node.children[path]):raise ValueError('Sapien AI children changed outside Blender')
                for item,child in zip(items,node.children[path]):
                    current[item['key']]=deepcopy(child)
                    if path in {('spawn points',), ('spawn formations',)}:
                        self.origin_frames[item['key']] = edits.spawn_frame(item), item.get('pose_frame')
        self.origins.update(deepcopy(current))
        # Cache already-interned names/variants. Empty IDs are always zero.
        for identity,k,values in o.rows(state):
            node=current[k]
            for path,at,_,spec in fields(o.layout,node.definition):
                if len(path)==1 and spec['type']=='string_id' and path[0] in values:
                    self.strings.setdefault(values[path[0]],struct.unpack_from('<I',node.raw,at)[0])
        return current,guards

    def document(self, baseline):
        encoded=edits.encode(baseline)
        if encoded not in self.documents:
            from ..tags.backend import read_only_tags
            from ..tags.scenario import ScenarioDocument
            o=self.owner
            with read_only_tags(),ScenarioDocument(o.document.system_path,tags_root=o.document.tags_root,game='reach',must_exist=True) as doc:
                # Stable Blender keys are preserved across Save; the file uses
                # canonical keys. Compare values and references by native slot.
                actual=edits.snapshot(doc)
                if not equivalent(baseline,actual):raise PendingEdit('AI baseline differs from the saved tag; reload AI placements')
                self.documents[encoded]=doc.tag.write_to_bytes()
        doc=copy(self.owner.document)
        doc._tag=doc.api.TagFile.read_from_bytes(self.documents[encoded])
        return doc

    def prepare(self, baseline, desired, *, palette_paths=None, frame_plan=None):
        o=self.owner
        doc=self.document(baseline)
        try:edits.stage(doc,edits.Edit(edits.revision(doc),edits.encode(baseline),edits.encode(desired)))
        except (ValueError,IndexError,KeyError) as exc:raise PendingEdit(str(exc)) from exc
        _,guards=self.remember(o.model)
        previous_rows = {key: row for _, key, row in o.rows(o.model)}
        pose_bindings = []
        frame_table = None
        # Existing modeled fields are guarded against outside edits, even
        # though hidden fields are preserved from the current native records.
        guards.extend(o.owned_guards())
        def template_key(item, kind, squad=None):
            k=item['key']
            if k in self.origins:return k
            index=item.get('template',item['native'])
            if index<0:return None
            if kind=='group':source=baseline['groups'][index]
            elif kind=='squad':source=baseline['squads'][index]
            else:
                si=squad.get('template',squad['native'])
                if si<0:return None
                children = {'cell': 'cells', 'point': 'points', 'formation': 'formations'}
                source=baseline['squads'][si][children[kind]][index]
            return source['key']
        def build(item,row,kind,squad=None):
            nonlocal frame_table
            from .sapien_ai import DEFINITIONS, live_spawn_frame
            definition = DEFINITIONS[kind]
            source_key = template_key(item,kind,squad)
            original = self.origins.get(source_key)
            node = deepcopy(original) if original is not None else from_tag(o.layout,row,definition)
            names={'group':('name','parent','initial objective'),'squad':(*edits.SQUAD_FIELDS,'parent'),
                   'cell':edits.CELL_FIELDS,'point':(*edits.POINT_FIELDS,'cell','position','facing (yaw, pitch)','roll'),
                   'formation': edits.FORMATION_FIELDS}[kind]
            if kind in {'point','cell','formation'}:
                script='Placement script' if kind=='cell' else 'placement script'
                previous=previous_rows.get(item['key'])
                if previous is None:
                    # Duplicates preserve compiled bindings; fresh entries have
                    # no compiled script. Changing scripts remains explicit.
                    if original is None and item['fields'][script]:raise PendingEdit('Save and compile placement scripts separately')
                    if original is not None:
                        at=next(at for path,at,_,_ in fields(o.layout,definition) if path==(script,))
                        if self.strings.get(item['fields'][script])!=struct.unpack_from('<I',original.raw,at)[0]:
                            raise PendingEdit('Save and compile placement scripts separately')
                elif previous[script]!=item['fields'][script]:raise PendingEdit('Save and compile placement scripts separately')
            if kind in {'point','formation'}:
                offsets = {name: at for name, at, _, _ in o.layout.fields(definition)}
                frame, = struct.unpack_from('<h', node.raw, offsets['reference frame'])
                desired_frame = edits.spawn_frame(item) if 'frame' in item else edits.value(row, 'reference frame', -1)
                old_index, old_binding = self.origin_frames.get(source_key, (desired_frame, item.get('pose_frame')))
                if old_index != desired_frame or frame != desired_frame or previous is None and desired_frame >= 0:
                    from .sapien_reference_frames import read_table
                    if frame_table is None:
                        frame_table, _, frame_guards = read_table(o)
                        guards.extend(frame_guards)
                    if original is not None:
                        if old_index >= 0 and not old_binding or frame != (live_spawn_frame(frame_table, old_binding) if old_binding else -1):
                            raise PendingEdit('The spawn reference frame differs from the loaded tag. Reload before editing its squad.')
                    binding = item.get('pose_frame')
                    if desired_frame >= 0 and (not binding or binding[0] != desired_frame):
                        raise PendingEdit('The target spawn reference frame is unresolved.')
                    frame = live_spawn_frame(frame_plan.layout if frame_plan else frame_table, binding) if desired_frame >= 0 else -1
                    struct.pack_into('<h', node.raw, offsets['reference frame'], frame)
            if kind == 'point' and frame >= 0:
                names = [name for name, value in item['fields'].items()
                         if name != 'structure bsp' and (previous is None or value != previous[name])]
                assigned = next((i for i, cell in enumerate(squad['cells']) if cell['key'] == item['cell']), -1)
                if previous is None or assigned != previous['cell']:
                    names.append('cell')
            if kind == 'formation':
                names = [name for name in edits.FORMATION_FIELDS if previous is None or previous[name] != item['fields'][name]]
                if previous is None or previous['conditions'] != item['conditions']:
                    start = offsets['place on']
                    conditions = bytes(tag_struct(row, 'place on').raw)
                    if edits.condition_template(node.raw[start:start+len(conditions)]) != edits.condition_template(conditions):
                        raise PendingEdit('The formation spawn conditions differ from the loaded tag. Reload before editing its squad.')
                    node.raw[start:start+len(conditions)] = conditions
            if kind == 'formation' or kind == 'point' and frame >= 0:
                bsp, = struct.unpack_from('<h', node.raw, offsets['structure bsp'])
                # A restored row can have no accepted model. Its preserved
                # template then supplies the last position and orientation.
                pose_fields = []
                for key, name in (('position', 'position'), ('rotation', 'facing (yaw, pitch)')):
                    old = (previous[key] if previous is not None else
                           list(struct.unpack_from('<3f', node.raw, offsets[name])))
                    if old != item[key]:
                        pose_fields.append(name)
                        if key == 'rotation':
                            pose_fields.append('roll')
                if (frame >= 0 or pose_fields) and bsp != edits.value(row, 'structure bsp', -1):
                    raise PendingEdit('The spawn BSP differs from the loaded tag. Reload before moving it.')
                if frame >= 0 and pose_fields:
                    binding = item.get('pose_frame')
                    if frame_plan and edits.spawn_frame(item) >= edits.DRAFT_FRAME:
                        planned = edits.pose_binding(frame_plan.layout, frame, bsp)
                        if not binding or not planned or planned[1:] != binding[1:]:
                            raise PendingEdit('The new spawn frame or its BSP changed before publishing.')
                    else:
                        pose_bindings.append((frame, bsp, binding))
                names.extend(pose_fields)
            set_fields(o.layout,node,row,names)
            if kind=='cell':
                for name in edits.CHOICES:
                    spec=next(spec for path,_,_,spec in fields(o.layout,definition) if path==(name,))
                    # Weighted choice rows contain only inline spawn conditions,
                    # a palette index and a weight. Use the staged tag's exact row.
                    node.children[(name,)] = [from_tag(o.layout, r, o.layout.child(spec)) for r in block(row, name)]
            if palette_paths is not None and kind in {'cell', 'point'}:
                from . import sapien_ai_palettes as refs
                offsets = {name: at for name, at, _, _ in o.layout.fields(definition)}
                references = refs.POINT_FIELDS.items() if kind == 'point' else (('vehicle type', 'vehicle'),)
                for name, palette in references:
                    struct.pack_into('<h',node.raw,offsets[name],refs.index(item['fields'][name],palette,desired['palettes'],palette_paths))
                if kind == 'cell':
                    for name, (palette, fieldname) in edits.CHOICES.items():
                        for child, entry in zip(node.children[(name,)],item['choices'][name]):
                            at = next(at for name_, at, _, _ in o.layout.fields(child.definition) if name_ == fieldname)
                            struct.pack_into('<h',child.raw,at,refs.index(entry['index'],palette,desired['palettes'],palette_paths))
            return node
        groups=[];squads=[]
        for item,row in zip(desired['groups'],block(doc.tag.root(),'squad groups')):
            node=build(item,row,'group')
            value=dict(name=item['name'],parent=-1,objective=item['objective'])
            oi,_,_=o.initial_assignment(item['key'],value,desired['objectives'],'group')
            struct.pack_into('<h',node.raw,34,oi);groups.append(node)
        for item,row in zip(desired['squads'],block(doc.tag.root(),'squads')):
            node=build(item,row,'squad')
            oi,ti,_=o.initial_assignment(item['key'],item['fields'],desired['objectives'],'squad')
            struct.pack_into('<hh',node.raw,42,oi,ti)
            if hasattr(o.objectives,'navigation'):
                zi=o.objectives.navigation.squad_zone(item['key'],item['fields']['initial zone'],desired['zones'])
                struct.pack_into('<h',node.raw,40,zi)
            node.children[('spawn points',)]=[build(p,r,'point',item) for p,r in zip(item['points'],block(row,'spawn points'))]
            if 'formations' in item:
                formations = block(row, 'spawn formations')
                if len(formations) != len(item['formations']):
                    raise PendingEdit('Review the formation list before syncing this squad.')
                node.children[('spawn formations',)] = [build(f,r,'formation',item) for f,r in zip(item['formations'],formations)]
            if item['branch']=='designer':
                node.children[('designer','cells')]=[build(c,r,'cell',item) for c,r in zip(item['cells'],block(tag_struct(row,'designer'),'cells'))]
            squads.append(node)
        from .sapien_ai import local_pose_guards
        guards.extend(local_pose_guards(o, pose_bindings))
        return groups,squads,list(dict(guards).items())

    def operations(self, operations, deadline):
        return self.owner.objectives.tree.operations(operations,deadline)

    def intern(self, names, deadline):
        intern_strings(self.owner.process, self.strings, names, self.operations, deadline)

    def fill(self, jobs, deadline):
        """Allocate/write by depth, avoiding a round trip for every AI row."""
        o=self.owner;p=o.process;layer=list(jobs)
        while layer:
            writes=[];allocations=[];children=[];work=[]
            for header,nodes in layer:
                if not nodes:continue
                stride=len(nodes[0].raw);addresses,_=o.block(header,stride,65536)
                if len(addresses)!=len(nodes):raise ValueError('Invalid staged AI block size')
                for address,node in zip(addresses,nodes):work.append((address,node,p.read(address,stride)))
            self.intern([name for _,n,_ in work for name in n.strings.values()],deadline)
            for address,node,old in work:
                raw=bytearray(node.raw)
                for path,at,_,spec in fields(o.layout,node.definition):
                    if spec['type']=='block':
                        raw[at:at+12]=old[at:at+12]
                        values=node.children[path]
                        if values:
                            allocations.append((1,address+at,len(values),0,0));children.append((address+at,values))
                    elif spec['type']=='string_id' and at in node.strings:
                        struct.pack_into('<I',raw,at,self.strings[node.strings[at]])
                for at in range(0,len(raw),64):writes.append((address+at,old[at:at+64],bytes(raw[at:at+64])))
            for start in range(0,len(writes),native.MAX_ROWS):
                native.exchange(o.session,o.expected,[],writes[start:start+native.MAX_ROWS],deadline)
            self.operations(allocations,deadline);layer=children


def canonical(state):
    result=deepcopy(state)
    for i,g in enumerate(result['groups']):g['native']=i;g.pop('template',None)
    for i,s in enumerate(result['squads']):
        s['native']=i;s.pop('template',None)
        for name in ('cells','points','formations'):
            for j,r in enumerate(s.get(name, ())):r['native']=j;r.pop('template',None)
    return result


def shape(state):
    return ([g['key'] for g in state['groups']],[(s['key'],s['branch'],[c['key'] for c in s['cells']],
            [p['key'] for p in s['points']], [f['key'] for f in s.get('formations', ())]) for s in state['squads']])


def equivalent(a,b):
    from .sapien_ai import rows
    return (edits.equal([value for _,_,value in rows(canonical(a))],[value for _,_,value in rows(canonical(b))])
            and a['palettes']==b['palettes'])
