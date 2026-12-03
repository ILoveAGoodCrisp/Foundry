"""Stable AI targets for native selectors and compiled HaloScript literals."""
import struct

from .sapien_objective_tree import PendingEdit


def indices(state):
    result={g['key']:i for i,g in enumerate(state['groups'])}
    for i,s in enumerate(state['squads']):
        result[s['key']]=i
        result.update({p['key']:(i,j) for j,p in enumerate(s['points'])})
        result.update({f['key']:(i,j) for j,f in enumerate(s.get('formations', ()))})
    return result


def source_keys(state):
    return {kind:[r['key'] for r in state[name]] for kind,name in (('group','groups'),('squad','squads'))}


class References:
    def __init__(self, owner, *, relocated_patrols=None):
        self.owner=owner;self.native={};self.scripts={}
        layout=owner.layout;cache={}
        kinds={'squads_block':'squad','squad_groups_block':'group'}
        keys=({'group':owner.slots.keys['groups'],'squad':owner.slots.keys['squads']}
              if hasattr(owner,'slots') else source_keys(owner.model))
        def relevant(d):
            if d in cache:return cache[d]
            cache[d]=False
            for spec in layout.schema['structs'][d]['fields']:
                kind=spec['type']
                if kind.endswith('block_index') and spec.get('definition') in kinds:cache[d]=True
                elif kind=='block' and relevant(layout.child(spec)):cache[d]=True
                elif kind=='struct' and relevant(spec['definition']):cache[d]=True
            return cache[d]
        def visit(address,definition,guards):
            for _,at,size,spec in layout.fields(definition):
                kind=spec['type']
                if kind.endswith('block_index') and spec.get('definition') in kinds:
                    raw=owner.process.read(address+at,size);index=struct.unpack('<h',raw)[0]
                    target=kinds[spec['definition']]
                    if index>=len(keys[target]):raise PendingEdit('A native AI selector points outside the loaded scenario')
                    self.native[address+at]=dict(key=keys[target][index] if index>=0 else None,raw=raw,guards=guards,root_block=root_name)
                elif kind=='struct' and relevant(spec['definition']):visit(address+at,spec['definition'],guards)
                elif kind=='block' and relevant(layout.child(spec)):
                    child=layout.child(spec);rows,more=owner.block(address+at,layout.schema['structs'][child]['size'],65536)
                    for row in rows:visit(row,child,guards+more)
        root=layout.schema['blocks'][layout.schema['block']]['struct']
        for name,at,_,spec in layout.fields(root):
            if spec['type']!='block' or name in {'squads','squad groups','ai objectives','actual cues'}:continue
            child=layout.child(spec)
            if not relevant(child):continue
            root_name=name
            rows,guards=owner.block(owner.root+at,layout.schema['structs'][child]['size'],65536)
            for row in rows:visit(row,child,guards)
        if relocated_patrols is not None:
            # Only the patrol block moved. Preserve hidden targets on other
            # selectors and compiled literals, including deleted squads that
            # undo may restore later.
            for address,ref in self.native.items():
                old=relocated_patrols.native.get(address)
                if ref['root_block']!='squad patrols' and old and old['raw']==ref['raw']:ref['key']=old['key']
            self.scripts=relocated_patrols.scripts

    def capture_scripts(self):
        o=self.owner;p=o.process
        at=p.base+0x4770ce0;pointer=p.read(at,8);pool=struct.unpack('<Q',pointer)[0]
        header=p.read(pool,0x58)
        if struct.unpack_from('<Q',header,0x20)[0]!=24 or not header[0x31]:raise ValueError('Unexpected Sapien script pool')
        count=struct.unpack_from('<I',header,0x44)[0];data=struct.unpack_from('<Q',header,0x50)[0]
        if count>65536 or data<0x10000:raise ValueError('Invalid Sapien script pool')
        guards=[(at,pointer),(pool+0x20,header[0x20:0x28]),(pool+0x50,header[0x50:0x58])]
        payload=p.read(data,count*24) if count else b'';active=set()
        squads={o.slots.index('squads',s['key']):s for s in o.model['squads']}
        groups={o.slots.index('groups',g['key']):g for g in o.model['groups']}
        for i in range(count):
            raw=payload[i*24:(i+1)*24];address=data+i*24+16
            salt=struct.unpack_from('<H',raw)[0];kind,flags=struct.unpack_from('<HH',raw,4)
            if not salt or kind!=19 or not flags&1 or flags&(4|16):continue
            token=(address,raw[:16]);active.add(token)
            if token in self.scripts:continue
            value=struct.unpack_from('<I',raw,16)[0];category=value&0xe0000000
            if value==0xffffffff or category not in {0x20000000,0x40000000,0x80000000,0xa0000000}:continue
            try:
                if category==0x20000000 and not value&0x1fff0000:key=squads[value&0xffff]['key']
                elif category==0x40000000 and not value&0x1fff0000:key=groups[value&0xffff]['key']
                elif category==0x80000000:key=squads[(value>>16)&0x1fff]['points'][value&0xffff]['key']
                elif category==0xa0000000:key=squads[(value>>16)&0x1fff]['formations'][value&0xffff]['key']
                else:continue
            except (IndexError,KeyError):raise PendingEdit('A compiled AI literal points outside the loaded scenario')
            self.scripts[token]=dict(key=key,category=category,raw=raw[16:20])
        self.scripts={k:v for k,v in self.scripts.items() if k in active}
        return guards

    def plan(self, desired, *, mapping=None):
        script_guards=self.capture_scripts();mapping=indices(desired) if mapping is None else mapping;writes=[];guards=[]
        for address,ref in self.native.items():
            target=mapping.get(ref['key'],-1);new=struct.pack('<h',target)
            guards.extend(ref['guards']);guards.append((address,ref['raw']))
            if new!=ref['raw']:writes.append((address,ref['raw'],new))
        for (address,identity),ref in self.scripts.items():
            target=mapping.get(ref['key'],-1)
            if target == -1 and ref['category'] == 0xa0000000:
                raise PendingEdit('A running compiled script still references this formation. Update and compile it before deleting the formation.')
            value=0xffffffff if target==-1 else (ref['category']|target[0]<<16|target[1] if isinstance(target,tuple) else ref['category']|target)
            new=struct.pack('<I',value)
            guards.extend(script_guards);guards.extend(((address-16,identity),(address,ref['raw'])))
            if new!=ref['raw']:writes.append((address,ref['raw'],new))
        return writes,list(dict(guards).items())

    def acknowledge(self,writes):
        values={a:v for a,_,v in writes}
        for address,ref in self.native.items():
            if address in values:ref['raw']=values[address]
        for (address,_),ref in self.scripts.items():
            if address in values:ref['raw']=values[address]
