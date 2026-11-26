"""Read compiler-owned tag fields and retain a native recovery copy."""
import struct
import time
import ctypes as C
from ctypes import wintypes as W

from . import sapien_sync_native as native
from .sapien_authoring import Memory, TABLE
from .sapien_objective_tree import Layout
from ..tags import scenario_compilation as tags
from ..tags.scenario_ai import block,value
from copy import deepcopy
import json


class UnsavedReferences(ValueError):
    """Verified live output cannot be mapped to the saved scenario."""


# These fields provide the names, line order and expressions for Sapien's
# generated performance drivers. Spatial and other playback settings stay
# independent of the compiled script payload.
PERFORMANCE_SOURCES = (
    'name', 'script name', 'global name', 'flags',
    ('Actors', ('Actor name',)),
    ('Lines', ('name', 'flags', ('Script fragments', ('fragment placement', 'fragment type', 'fragment', 'branch target')))),
)


class CompiledMemory(Memory):
    def __init__(self, session):
        super().__init__(session)
        self.layout = Layout()
        self.fields = {n:(at,size,spec) for n,at,size,spec in self.layout.fields('scenario_struct_definition')}
        self.strings={0:''}

    def load_strings(self):
        p=self.process
        header=p.read(struct.unpack('<Q',p.read(p.base+0x47590d0,8))[0],0x58)
        buckets,capacity,width=struct.unpack_from('<III',header,0x20)
        count=struct.unpack('<I',p.read(p.base+0x47590b8,4))[0]
        if width!=4 or not 0<count<=capacity<=524288 or buckets>1048576:
            raise ValueError('Unverified Sapien string table')
        table=struct.unpack('<Q',p.read(p.base+0x47590d0,8))[0]
        # The native hash table allocates entries from its free-list tail.
        # Reading only the first `count` entries would miss most active IDs.
        rows=p.read(table+(buckets+11)*8,capacity*28)
        blob_size=struct.unpack('<I',p.read(p.base+0x47590a8,4))[0]
        if blob_size>32*1024*1024:raise ValueError('Sapien string data is too large')
        blob=p.read(struct.unpack('<Q',p.read(p.base+0x47590a0,8))[0],blob_size)
        for at in range(0,len(rows),28):
            key=struct.unpack_from('<Q',rows,at)[0];offset=struct.unpack_from('<I',rows,at+24)[0]
            if 0<key<=0x7fffffff and offset<len(blob):
                end=blob.find(b'\0',offset,min(len(blob),offset+128))
                if end>=0:self.strings[key]=blob[offset:end].decode('utf-8',errors='strict')

    def text(self, identifier):
        if identifier not in self.strings:
            raise ValueError(f'Cannot resolve Sapien string ID {identifier:#x}')
        return self.strings[identifier]

    def read_field(self, address, spec, field):
        kind=spec['type'];p=self.process
        if kind=='block':
            definition=self.layout.child(spec);size=self.layout.schema['structs'][definition]['size']
            rows,_=self.block(address,size,65536);target=field.as_block();target.clear()
            for where in rows:self.read_row(where,definition,target[target.add()])
        elif kind=='struct':self.read_row(address,spec['definition'],field.as_struct())
        elif kind=='data':field.set(self.data(address))
        elif kind=='tag_reference':
            group,token,length,datum=struct.unpack('<4I',p.read(address,16))
            if length>255:raise ValueError('Invalid compiled tag reference')
            text=p.read(self.pointer(token,length+1),length+1)[:-1].decode('ascii') if length else ''
            field.set((group,text))
        elif kind=='string_id':field.set(self.text(struct.unpack('<I',p.read(address,4))[0]))
        elif kind in {'string','long_string'}:
            size=spec.get('definition',32) if kind=='string' else 256
            if not isinstance(size,int):size=32
            field.set(p.read(address,size).split(b'\0',1)[0].decode('utf-8'))
        elif kind in {'short_integer','short_enum','short_block_index','custom_short_block_index'}:field.set(struct.unpack('<h',p.read(address,2))[0])
        elif kind=='long_integer':field.set(struct.unpack('<i',p.read(address,4))[0])
        elif kind=='long_flags':
            bits=struct.unpack('<I',p.read(address,4))[0];names=field.options().names
            if bits>>len(names):raise ValueError('Unknown compiled-source flags')
            for i,name in enumerate(names):field.set_flag(name,bool(bits&(1<<i)))
        elif kind not in {'pad','skip','terminator','useless_pad','custom','explanation'}:
            raise ValueError('Unsupported compiled field '+kind)

    def read_row(self, address, definition, target):
        for name,offset,size,spec in self.layout.fields(definition):
            field=target.field(name) if name else None
            if field is not None and size:self.read_field(address+offset,spec,field)

    def name(self,address,definition):
        entry=next(((at,size,spec) for n,at,size,spec in self.layout.fields(definition) if n=='name'),None)
        if entry is None:return None
        offset,size,spec=entry;raw=self.process.read(address+offset,size)
        return self.text(struct.unpack('<I',raw)[0]) if spec['type']=='string_id' else raw.split(b'\0',1)[0].decode('utf-8')

    def rows(self,address,spec):
        definition=self.layout.child(spec)
        return self.block(address,self.layout.schema['structs'][definition]['size'],65536)[0],definition

    def matched(self,addresses,definition,rows):
        names={}
        for address in addresses:names.setdefault(self.name(address,definition),[]).append(address)
        result=[]
        for index,row in enumerate(rows):
            name=value(row,'name');choices=names.get(name,())
            if name and len(choices)==1:result.append(choices[0])
            elif len(addresses)==len(rows) and self.name(addresses[index],definition)==name:result.append(addresses[index])
            else:raise UnsavedReferences('Live script bindings differ from the saved scenario. Save Scenario Tag and compile again.')
        return result

    def compiled_links(self,address,definition,target):
        for name,offset,size,spec in self.layout.fields(definition):
            field=target.field(name) if name else None
            if not size or field is None:continue
            if tags.compiled_field(target,field):self.read_field(address+offset,spec,field)
            elif spec['type']=='struct':self.compiled_links(address+offset,spec['definition'],field.as_struct())
            elif spec['type']=='block':
                addresses,child=self.rows(address+offset,spec);saved=field.as_block()
                # Only descend blocks which can contain generated script links.
                if not self.linked(child):continue
                for at,row in zip(self.matched(addresses,child,saved),saved):self.compiled_links(at,child,row)

    def linked(self,definition):
        for name,_,_,spec in self.layout.fields(definition):
            if 'script index' in name.casefold() or definition=='script_fragment_block':return True
            if spec['type']=='struct' and self.linked(spec['definition']):return True
            if spec['type']=='block' and self.linked(self.layout.child(spec)):return True
        return False

    def names(self,name):
        offset,_,spec=self.fields[name];addresses,definition=self.rows(self.root+offset,spec)
        return [self.name(at,definition) for at in addresses]

    def point_projection(self,root):
        from ..tags.scenario_script_points import PointSet
        offset,_,spec=self.fields['scripting data']
        groups,definition=self.rows(self.root+offset,spec)
        if len(groups)>1:raise ValueError('Unexpected script point data layout')
        live=[]
        if groups:
            at,_,child_spec=next((at,size,s) for n,at,size,s in self.layout.fields(definition) if n=='point sets')
            sets,child=self.rows(groups[0]+at,child_spec)
            points_at,_,points_spec=next((at,size,s) for n,at,size,s in self.layout.fields(child) if n=='points')
            for address in sets:
                points,point_definition=self.rows(address+points_at,points_spec)
                live.append(PointSet(self.name(address,child),tuple(self.name(p,point_definition) for p in points)))
        groups=block(root,'scripting data')
        saved=[PointSet(value(row,'name'),tuple(value(p,'name') for p in block(row,'points')))
               for row in block(groups[0],'point sets')] if groups else []
        mapping={};names=[s.name for s in saved]
        for si,item in enumerate(live):
            target=names.index(item.name) if names.count(item.name)==1 else -1
            mapping[(si<<16)|0xffff]=((target<<16)|0xffff) if target>=0 else None
            for pi,name in enumerate(item.names):
                points=saved[target].names if target>=0 else ()
                index=points.index(name) if points.count(name)==1 else -1
                mapping[(si<<16)|pi]=((target<<16)|index) if index>=0 else None
        return live,mapping

    def project(self,root):
        """Compile uses persistent live slots; disk uses saved compact indices."""
        mapping={}
        def indices(name):
            before=self.names(name);after=[value(r,'name') for r in block(root,name)]
            return {i:after.index(n) for i,n in enumerate(before) if after.count(n)==1 and before.count(n)==1}
        simple={'trigger_volume':'trigger volumes','cutscene_flag':'cutscene flags',
                'cutscene_camera_point':'cutscene camera points','cutscene_title':'cutscene titles',
                'starting_profile':'player starting profile','device_group':'device groups',
                'zone_set':'zone sets','designer_zone':'designer zone sets',
                'ai_command_list':'Orders','cinematic_lightprobe':'cinematic lighting palette'}
        options=self.layout.schema['enums_flags']['hs_types_enum']['options']
        types={n.split('{')[0]:i for i,n in enumerate(options)}
        point_sets,points=self.point_projection(root)
        for kind,name in simple.items():
            if kind in types and name in self.fields and self.names(name)!=[value(r,'name') for r in block(root,name)]:
                mapping[types[kind]]=indices(name)
        object_names=indices('object names')
        for kind,index in types.items():
            if kind=='object_name' or kind.endswith('_name') and kind[:-5] in {'unit','vehicle','weapon','device','scenery','effect_scenery'}:
                if self.names('object names')!=[value(r,'name') for r in block(root,'object names')]:mapping[index]=object_names
        squads=indices('squads');groups=indices('squad groups');objectives=indices('ai objectives')
        task_maps={};point_maps={};ai_changed=False
        for name,outer,destination in (('ai objectives',objectives,task_maps),('squads',squads,point_maps)):
            offset,_,spec=self.fields[name];addresses,definition=self.rows(self.root+offset,spec)
            ai_changed|=self.names(name)!=[value(r,'name') for r in block(root,name)]
            child_name='tasks' if name=='ai objectives' else 'spawn points'
            child_at,_,child_spec=next((at,size,s) for n,at,size,s in self.layout.fields(definition) if n==child_name)
            for old,new in outer.items():
                children,child=self.rows(addresses[old]+child_at,child_spec)
                saved=block(block(root,name)[new],child_name);live_names=[self.name(at,child) for at in children]
                saved_names=[value(r,'name') for r in saved]
                ai_changed|=live_names!=saved_names
                destination[old]={i:saved_names.index(n) for i,n in enumerate(live_names) if n and saved_names.count(n)==1}
        for node in block(root,'hs syntax datums'):
            kind=value(node,'type');flags=value(node,'flags')
            if not value(node,'datum header') or not flags&1 or flags&(4|16):continue
            raw=value(node,'data')&0xffffffff
            if raw==0xffffffff:continue
            new=raw
            if kind in mapping:
                if raw not in mapping[kind]:raise UnsavedReferences(f'A compiled {options[kind]} reference ({raw:#x}) targets an unsaved or retired definition. Save Scenario Tag and compile again.')
                new=mapping[kind][raw]
            elif kind==types.get('point_reference'):
                from ..tags.scenario_script_points import remapped_reference
                if raw not in points or points[raw] is None:
                    raise UnsavedReferences('Compiled script references an unsaved script point. Save Scenario Tag and compile again.')
                try:
                    new=remapped_reference(point_sets,points,raw)
                except ValueError as exc:
                    raise UnsavedReferences(str(exc)) from exc
            elif ai_changed and kind==types.get('ai'):
                category=raw&0xe0000000;i=raw&0xffff
                try:
                    if category in {0x20000000,0x40000000}:new=category|({0x20000000:squads,0x40000000:groups}[category][i])
                    elif category==0xc0000000:
                        ti=(raw>>16)&0x1fff;new=category|objectives[i]|((ti if ti==0x1fff else task_maps[i][ti])<<16)
                    elif category==0x80000000:
                        si=(raw>>16)&0x1fff;new=category|(squads[si]<<16)|point_maps[si][i]
                except KeyError as exc:
                    raise UnsavedReferences(f'A compiled AI reference ({raw:#x}) has no saved definition. Save Scenario Tag and compile again.') from exc
            if new!=raw:node.field('data').set(new if new<0x80000000 else new-0x100000000)

    def performance_sources_match(self, address, definition, row, fields):
        layout = {name: (offset, size, spec) for name, offset, size, spec in self.layout.fields(definition)}
        live = self.process.read(address, self.layout.schema['structs'][definition]['size'])
        saved_raw = row.raw
        for field in fields:
            if isinstance(field, tuple):
                name, children = field
                offset, _, spec = layout[name]
                addresses, child = self.rows(address + offset, spec)
                saved = block(row, name)
                if len(addresses) != len(saved) or not all(
                        self.performance_sources_match(at, child, item, children) for at, item in zip(addresses, saved)):
                    return False
                continue
            offset, size, spec = layout[field]
            raw = live[offset:offset + size]
            if spec['type'] == 'string_id':
                if self.text(struct.unpack('<I', raw)[0]) != value(row, field, ''):
                    return False
            elif spec['type'] == 'long_string':
                if raw.split(b'\0', 1)[0].decode('utf-8') != value(row, field, ''):
                    return False
            elif raw != saved_raw[offset:offset + size]:
                return False
        return True

    def check_performance_sources(self, root):
        offset, _, spec = self.fields['thespian']
        addresses, definition = self.rows(self.root + offset, spec)
        live = [(self.name(address, definition), address) for address in addresses]
        saved = list(block(root, 'thespian'))
        # Blender leaves retired native slots as tombstones until reload.
        # Sapien binds performance scripts by name regardless of root order.
        named = {name: address for name, address in live if name}
        disk = {value(row, 'name'): row for row in saved}
        if (len(named) != sum(bool(name) for name, _ in live) or len(disk) != len(saved)
                or named.keys() != disk.keys() or not all(
                    self.performance_sources_match(named[name], definition, row, PERFORMANCE_SOURCES)
                    for name, row in disk.items())):
            raise UnsavedReferences('The compiled performance drivers use unsaved performance changes. Save Scenario Tag and compile again.')

    def export(self, snapshot):
        from ..tags.backend import read_only_tags
        from ..tags.scenario import ScenarioDocument
        self.check();self.load_strings()
        with read_only_tags(),ScenarioDocument(snapshot.path,tags_root=snapshot.root,game='reach',must_exist=True) as d:
            self.check_performance_sources(d.tag.root())
            for name in tags.PAYLOADS:
                offset,_,spec=self.fields[name]
                self.read_field(self.root+offset,spec,d.tag.root().field(name))
            tags.validate_payload(d.tag.root())
            for name, (offset,_,spec) in self.fields.items():
                if name.casefold() not in tags.LINK_BLOCKS:continue
                addresses,definition=self.rows(self.root+offset,spec);saved=block(d.tag.root(),name)
                for at,row in zip(self.matched(addresses,definition,saved),saved):self.compiled_links(at,definition,row)
            self.project(d.tag.root())
            self.check()
            return d.tag.write_to_bytes()

    def pointer(self, token, size):
        page = struct.unpack('<Q', self.process.read(self.process.base+TABLE+(token>>28)*8,8))[0]
        pointer = (page+token*4)&0xffffffffffffffff
        if not 0x10000<=pointer<0x7fffffffffff-size:raise ValueError('Invalid compiled data pointer')
        return pointer

    def data(self, header):
        raw = self.process.read(header,20)
        size,token=struct.unpack_from('<I',raw)[0],struct.unpack_from('<I',raw,12)[0]
        if size>16*1024*1024:raise ValueError('Compiled data exceeds its bounded size')
        return self.process.read(self.pointer(token,size),size) if size else b''

    def operations(self, ops, deadline):
        return native.exchange(self.session,self.expected,[(self.root,self.process.read(self.root,4))],(),deadline,operations=ops)

    def private_window(self, deadline):
        from .game_view_capture import windows_api,find_window
        self.check();p=self.process
        _,user=windows_api()
        window=find_window(self.session.pid,include_hidden=True)
        if getattr(p,'sapien_script_window',None)!=window:
            callback = getattr(p, 'sapien_name_export_window', p.sapien_sync_callback + native.SCRIPT_WINDOW)
            result,=self.operations(((41,2,window,callback,p.sapien_sync_callback+native.SCRIPT_WNDPROC),),deadline)
            if result!=1:raise RuntimeError('Could not attach the private Sapien script commands')
            p.sapien_script_window=window
        user.SendMessageTimeoutW.argtypes=[W.HWND,W.UINT,W.WPARAM,W.LPARAM,W.UINT,W.UINT,C.POINTER(C.c_size_t)]
        user.SendMessageTimeoutW.restype=W.LPARAM
        return user, window

    def restore_vm(self, deadline):
        user, window = self.private_window(deadline)
        p=self.process;request=p.sapien_sync_callback+native.SCRIPT_REQUEST
        p.write(request,struct.pack('<IIQI',1,0,self.root,0))
        result=C.c_size_t()
        if not user.SendMessageTimeoutW(window,0x84b1,0,0,2,max(1,int((deadline-time.monotonic())*1000)),C.byref(result)):
            raise TimeoutError('Sapien did not acknowledge script recovery; check Live View before compiling again')
        raw=p.read(request,20)
        if not struct.unpack_from('<I',raw,16)[0] or result.value!=1:
            raise RuntimeError('Sapien could not restore the previous compiled scripts')
        self.check()


class Backup:
    def __init__(self, memory, deadline):
        self.m=memory;self.headers=[];self.links=[];self.active=True
        p=memory.process;slot=p.sapien_sync_callback+native.SCRIPT_DATA
        jobs=[]
        for name in sorted(tags.PAYLOADS):
            at,size,spec=memory.fields[name];address=memory.root+at;old=p.read(address,size)
            if spec['type']=='block':
                p.write(slot,bytes(8)+old[8:]);jobs.append((2,address,slot,0,0))
            else:
                p.write(slot,bytes(4)+old[4:12]+bytes(4)+old[16:])
                jobs.append((41,1,slot,len(memory.data(address)),0))
            self.headers.append((address,slot,size,spec['type']))
            slot+=32
        try:
            memory.operations(jobs,deadline)
            for address,slot,size,kind in self.headers:
                if kind=='data':
                    data=memory.data(address)
                    if data:p.write(memory.pointer(struct.unpack_from('<I',p.read(slot,20),12)[0],len(data)),data)
            self.capture_links()
        except BaseException:
            if not getattr(p,'sapien_sync_uncertain',False):self.close(max(deadline,time.monotonic()+5))
            raise

    def capture_links(self):
        m=self.m;p=m.process
        def visit(address,definition):
            raw=p.read(address,m.layout.schema['structs'][definition]['size'])
            for name,offset,size,spec in m.layout.fields(definition):
                if spec['type'] in {'block','struct'}:
                    if spec['type']=='struct':visit(address+offset,spec['definition'])
                    else:
                        child=m.layout.child(spec);rows,_=m.block(address+offset,m.layout.schema['structs'][child]['size'],65536)
                        for row in rows:visit(row,child)
                elif ((size and (spec['type'].endswith('integer') or spec['type'].endswith('block_index')) and 'script index' in name.casefold())
                      or (definition=='script_fragment_block' and name in {'script name','compile state'})):
                    self.links.append((address+offset,raw[offset:offset+size]))
        for name in tags.LINK_BLOCKS:
            entry=next((v for k,v in m.fields.items() if k.casefold()==name),None)
            if entry:
                at,_,spec=entry;definition=m.layout.child(spec)
                rows,_=m.block(m.root+at,m.layout.schema['structs'][definition]['size'],65536)
                for row in rows:visit(row,definition)

    def restore(self, deadline):
        m=self.m;p=m.process;m.check()
        writes=[]
        # Retire failed compiler allocations only after the saved compiled
        # roots and their VM have been restored successfully.
        failed=[]
        for address,slot,size,kind in self.headers:
            old=p.read(address,size);after=p.read(slot,size)
            writes.append((address,old,after));failed.append((slot,old,kind))
        writes.extend((at,p.read(at,len(raw)),raw) for at,raw in self.links)
        native.exchange(m.session,m.expected,(),writes,deadline)
        # The saved headers now belong to the live tag. Scratch must never
        # free them if VM recovery fails or its acknowledgement times out.
        for slot,raw,kind in failed:p.write(slot,raw)
        try:m.restore_vm(deadline)
        except BaseException:
            self.active=False
            p.sapien_sync_uncertain=True
            raise
        self.close(deadline)

    def close(self,deadline):
        if not self.active:return
        self.active=False
        self.m.check()
        self.m.operations([(1,slot,0,0,0) if kind=='block' else (41,1,slot,0,0)
                           for _,slot,_,kind in self.headers],deadline)


def refresh_bindings(session,compiled):
    """Rebind compiler-owned bytes without turning live compilation into a save.

    Scene authoring baselines keep their disk revisions. Validation documents
    receive the new script catalog/source; live syntax guards are recaptured
    from the VM, since old node addresses can have been recycled by compilation.
    """
    state=getattr(session,'sapien_authoring_state',{})
    owner=state.get('objectives')
    if owner is None:return
    tree=owner.tree;memory=CompiledMemory(session);memory.load_strings()
    tree.capture();owner.rebind()
    from .sapien_objective_slots import token
    from ..tags.scenario_resources import _copy_field
    # Read the new catalog without projecting it into any older authoring
    # namespace. Serialized validation syntax is unused: the native VM's typed
    # references below enforce structural remaps against the running code.
    source=deepcopy(owner.document.tag.write_to_bytes())
    document=owner.document.api.TagFile.read_from_bytes(source)
    for name in tags.PAYLOADS-{'hs syntax datums'}:
        at,_,spec=memory.fields[name];memory.read_field(memory.root+at,spec,document.root().field(name))
    block(document.root(),'hs syntax datums').clear()
    # Use the existing reference walker solely for its bounded VM scan.
    # Other reference families retain their already-acknowledged native guards.
    original_capture=tree.native
    stale={address for _,_,refs in tree.baselines.values() for ref in refs if ref.get('script')
           for address,_ in ref['values']}
    for address in stale:
        tree.reference_values.pop(address,None);tree.assignment_targets.pop(address,None)
    vm=[]
    p=memory.process;at=p.base+0x4770ce0;pointer=p.read(at,8);pool=struct.unpack('<Q',pointer)[0]
    header=p.read(pool,0x58);count=struct.unpack_from('<I',header,0x44)[0];data=struct.unpack_from('<Q',header,0x50)[0]
    if count>65536 or struct.unpack_from('<Q',header,0x20)[0]!=24:raise ValueError('Invalid recompiled script pool')
    guards=[(at,pointer),(pool+0x20,header[0x20:0x28]),(pool+0x50,header[0x50:0x58])]
    payload=p.read(data,count*24) if count else b''
    names=tree.slots.names()
    for index in range(count):
        raw=payload[index*24:(index+1)*24];kind,flags=struct.unpack_from('<HH',raw,4);operand=struct.unpack_from('<I',raw,16)[0]
        if not struct.unpack_from('<H',raw)[0] or kind!=19 or not flags&1 or flags&(4|16) or operand&0xe0000000!=0xc0000000:continue
        oi=operand&0xffff;ti=(operand>>16)&0x1fff
        if not 0<=oi<len(names) or ti!=0x1fff and not 0<=ti<len(names[oi]['tasks']):raise ValueError('Recompiled task literal is outside the live namespace')
        address=data+index*24
        vm.append((oi,ti,dict(script=True,values=[(address+16,raw[16:20])],guards=guards+[(address,raw[:16])])))
        tree.reference_values[address+16]=raw[16:20]
        tree.assignment_targets[address+16]=(names[oi]['name'],None if ti==0x1fff else names[oi]['tasks'][ti])

    def metadata(original,current):
        fields=memory.layout.fields(original.definition)
        for name,offset,size,spec in fields:
            if (((spec['type'].endswith('integer') or spec['type'].endswith('block_index')) and 'script index' in name.casefold())
                or (original.definition=='script_fragment_block' and name in {'script name','compile state'})):
                original.raw[offset:offset+size]=current.raw[offset:offset+size]
            elif spec['type']=='block' and name in original.children and name in current.children:
                for a,b in zip(original.children[name],current.children[name]):metadata(a,b)
    for key,(raw,nodes,refs) in list(tree.baselines.items()):
        model=json.loads(key[0]);space=tree.slots.spaces.get(token(model))
        if space is None:raise ValueError('Missing objective namespace after compilation')
        updated=deepcopy(nodes)
        for i,node in enumerate(updated):
            oi,tasks=space[i]
            for j,task in enumerate(node.children['tasks']):metadata(task,original_capture[oi].children['tasks'][tasks[j]])
        tag=owner.document.api.TagFile.read_from_bytes(raw)
        for name in tags.PAYLOADS:_copy_field(document.root().field(name),tag.root().field(name))
        inverse={oi:i for i,(oi,_) in enumerate(space)};newrefs=[r for r in refs if not r.get('script')]
        for oi,ti,ref in vm:
            item=dict(ref);logical=inverse.get(oi,-1);item['oi']=logical
            children=space[logical][1] if logical>=0 else []
            item['ti']=0x1fff if ti==0x1fff else children.index(ti) if ti in children else -1
            newrefs.append(item)
        tree.baselines[key]=(tag.write_to_bytes(),updated,newrefs)
    ai=state.get('ai')
    if ai is not None:ai.references.scripts.clear();ai.references.capture_scripts()


def same_authored(before,after):
    def authored(model):
        data=deepcopy(model)
        for objective in data:
            for task in objective['tasks']:
                for condition in task.get('conditions',[]):
                    condition.pop('name',None);condition.pop('state',None)
                for name in ('entry_index','command_index','exhaustion_index'):task.get('behaviour',{}).pop(name,None)
        return data
    from .sapien_objective_tree import normalized
    return authored(normalized(before))==authored(normalized(after))
