"""Guarded live Reach mission-marker edits; never compile or restart scripts."""
from copy import copy
from pathlib import Path
import struct

from .sapien_authoring import Memory, root_layout
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from ..tags import scenario_mission as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_ai import block
from ..tags.scenario_markers import block_definition, block_fields
from ..tags.scenario_resource_layout import references as resource_references


def field_rows(address, raw):
    """The guarded mailbox accepts at most 64 bytes in each row."""
    return [(address+i,raw[i:i+64]) for i in range(0,len(raw),64)]


def references(owner,before,after,*,mapping=None,types=None,labels=None):
    maps=tags.mappings(before,after) if mapping is None else mapping
    types=tags.TYPES if types is None else types
    labels=tags.HS_TYPES if labels is None else labels
    p=owner.process
    changed_indices={k for k,m in maps.items() if any(i!=j for i,j in m.items())}
    if not changed_indices:return [],[]
    address=p.base+0x4770ce0;pointer=p.read(address,8);pool=struct.unpack('<Q',pointer)[0]
    header=p.read(pool,0x58);count=struct.unpack_from('<I',header,0x44)[0];data=struct.unpack_from('<Q',header,0x50)[0]
    if struct.unpack_from('<Q',header,0x20)[0]!=24 or not header[0x31] or count>65536 or data<0x10000:
        raise PendingEdit('Unexpected Sapien script table layout.')
    guards=[(address,pointer),(pool+0x44,header[0x44:0x48]),(pool+0x50,header[0x50:0x58])];writes=[]
    renumber={k for k,m in maps.items() if any(j is not None and i!=j for i,j in m.items())}
    if changed_indices:
        at,stride=root_layout()['globals'];rows,more=owner.block(owner.root+at,stride,65536);guards.extend(more)
        for where in rows:
            value=p.read(where+32,2)
            if struct.unpack('<h',value)[0] in {types[k] for k in changed_indices}:
                raise PendingEdit('Mission-marker globals can retain indices. Update and compile their scripts separately before deletion.')
            guards.append((where+32,value))
    payload=p.read(data,count*24) if count else b''
    for i in range(count):
        raw=payload[i*24:(i+1)*24];salt=struct.unpack_from('<H',raw)[0];kind,flags=struct.unpack_from('<HH',raw,4)
        category=next((k for k,t in types.items() if t==kind),None)
        if not salt or not category or not flags&1:continue
        if flags&(4|16):
            if category in renumber:raise PendingEdit('Live mission-marker variables can retain indices. Finish or update their scripts first.')
            continue
        old=struct.unpack_from('<I',raw,16)[0]
        try:new=tags.remap(old,maps[category],labels[category])
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        guards.append((data+i*24,raw))
        if old!=new:writes.append((data+i*24+16,raw[16:20],struct.pack('<I',new)))
    return guards,writes


class Mission(Memory):
    def __init__(self,session,root,source,deadline):
        super().__init__(session);self.root_path=Path(root);self.source=source
        native.require_ready(self.process)
        self.layout=Layout();self.staging=object.__new__(Staging);self.staging.owner=self;self.staging.strings={'':0}
        with read_only_tags():self.document=ScenarioDocument(self.root_path/source,tags_root=self.root_path,game='reach',must_exist=True)
        self.current=tags.catalog(self.document);self.baselines={self.current.revision:self.current}
        self.documents={self.current.revision:self.document.tag.write_to_bytes()};self.accepted=None
        self.held=set()
        split=any(group=='cin*' for _,group,_ in resource_references(self.document))
        self.capture(self.current,deadline,allow_split=split)

    def capture(self,catalog,deadline,*,allow_split=False):
        if 'FLAG' not in self.held:
            self.staging.intern([r.name for r in catalog.rows if r.kind=='FLAG'],deadline)
        self.raw={};self.addresses={};self.guards=[]
        for kind,name in tags.BLOCKS.items():
            if kind in self.held:
                continue
            try:
                captured,guards=self.capture_rows(kind,name,tags.of_kind(catalog.rows,kind))
            except PendingEdit:
                if not allow_split or kind not in tags.TYPES:
                    raise
                self.held.add(kind)
                continue
            self.guards.extend(guards)
            for uid,address,raw in captured:
                self.raw[uid]=raw;self.addresses[uid]=address

    def capture_rows(self,kind,name,rows):
        at,stride=root_layout()[name]
        addresses,guards=self.block(self.root+at,stride,block_definition('reach',name)['max_count'])
        if len(rows)!=len(addresses):raise PendingEdit('Loaded mission markers differ from the saved tag. Reload Live View.')
        captured=[]
        for row,address in zip(rows,addresses):
            raw=self.process.read(address,stride)
            if kind=='FLAG':
                name_ok=struct.unpack_from('<I',raw,4)[0]==self.staging.strings[row.name]
                pos=struct.unpack_from('<3f',raw,8);rotation=(*struct.unpack_from('<2f',raw,20),0.)
                options_ok=struct.unpack_from('<h',raw,28)[0]==row.folder
            elif kind=='CAMERA':
                name_ok=raw[4:36].split(b'\0',1)[0].decode('utf8',errors='replace')==row.name
                pos=struct.unpack_from('<3f',raw,40);rotation=struct.unpack_from('<3f',raw,52)
                options_ok=struct.unpack_from('<Hh',raw)==(row.flags,row.camera_type)
            else:
                name_ok=raw[16:48].split(b'\0',1)[0].decode('utf8',errors='replace')==row.name
                pos=struct.unpack_from('<3f',raw);rotation=(0.,0.,0.)
                options_ok=(struct.unpack_from('<i',raw,12)[0]==row.comment_type and
                            raw[48:304].split(b'\0',1)[0].decode('utf8',errors='replace')==row.comment)
            if not name_ok or pos!=row.position or rotation!=row.rotation or not options_ok:
                raise PendingEdit('Loaded mission markers differ from Blender. Reload Live View before editing.')
            captured.append((row.uid,address,raw))
        return captured,guards

    def baseline(self,edit):
        if edit.revision not in self.baselines:
            with read_only_tags(),ScenarioDocument(self.root_path/self.source,tags_root=self.root_path,game='reach',must_exist=True) as doc:
                cat=tags.catalog(doc,edit.before);data=doc.tag.write_to_bytes()
            if cat.revision!=edit.revision or tags.values(cat.rows)!=tags.values(self.current.rows):
                raise PendingEdit('Mission markers changed outside Blender. Reload their editor and Live View.')
            self.baselines[cat.revision]=cat;self.documents[cat.revision]=data
        base=self.baselines[edit.revision]
        tags.validate(edit,base)
        # A restarted live session reads positional IDs from disk; the draft
        # supplies their stable identities only after its baseline is validated.
        if self.accepted is None:
            if tags.values(self.current.rows)!=tags.values(edit.before):raise PendingEdit('Loaded mission-marker baseline differs from Blender.')
            old=self.current.rows
            self.raw={b.uid:self.raw[a.uid] for a,b in zip(old,edit.before) if a.uid in self.raw}
            self.addresses={b.uid:self.addresses[a.uid] for a,b in zip(old,edit.before) if a.uid in self.addresses}
            self.current=tags.Catalog(base.revision,edit.before)
        return base

    def apply(self,edit,deadline):
        self.check()
        native.require_ready(self.process)
        if edit==self.accepted:return ''
        if any(tags.of_kind(edit.before,kind)!=tags.of_kind(edit.after,kind) for kind in self.held):
            raise PendingEdit('Merge Cutscenes and reopen Live View before editing the split mission markers.')
        try:
            base=self.baseline(edit)
            doc=copy(self.document);doc._tag=doc.api.TagFile.read_from_bytes(self.documents[base.revision])
            # Sources may have been saved by another authoring block meanwhile.
            desired=tags.stage(doc,edit).catalog
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        if desired.rows==self.current.rows:self.accepted=edit;return ''
        guards=list(self.guards);nodes={};old_by_id={r.uid:r for r in self.current.rows}
        for uid,raw in self.raw.items():
            if self.process.read(self.addresses[uid],len(raw))!=raw:
                raise native.DataChanged('A mission marker changed in Sapien. Restore Blender authority by reopening Live View.')
            guards.extend(field_rows(self.addresses[uid],raw))
        for kind,name in tags.BLOCKS.items():
            if kind in self.held:
                continue
            definition=block_definition('reach',name)['struct'];nodes[kind]=[]
            for row,tagrow in zip(tags.of_kind(desired.rows,kind),block(doc.tag.root(),name)):
                old=old_by_id.get(row.uid)
                if old:
                    node=tree.read(self,self.addresses[row.uid],definition,guards)
                    tree.set_fields(self.layout,node,tagrow,block_fields('reach',name))
                else:node=tree.from_tag(self.layout,tagrow,definition)
                nodes[kind].append(node)
        structural=any(tuple((r.uid,r.name) for r in tags.of_kind(self.current.rows,k))!=tuple((r.uid,r.name) for r in tags.of_kind(desired.rows,k)) for k in nodes)
        guards=list(dict(guards).items())
        if not structural:
            writes=[]
            for kind,items in nodes.items():
                for row,node in zip(tags.of_kind(desired.rows,kind),items):
                    old=self.raw[row.uid];raw=bytearray(node.raw)
                    if kind=='FLAG':raw[4:8]=old[4:8]
                    for (address,before),(_,after) in zip(field_rows(self.addresses[row.uid],old),field_rows(self.addresses[row.uid],bytes(raw))):
                        if before!=after:writes.append((address,before,after))
            if len(guards)+len(writes)>native.MAX_ROWS:
                raise PendingEdit('Too many mission markers for one live update. Stop Live View before saving these edits, then reopen it.')
            if writes:native.exchange(self.session,self.expected,guards,writes,deadline)
        else:
            more,ref_writes=references(self,self.current.rows,desired.rows);guards.extend(more)
            if len(guards)+len(ref_writes)+len(nodes)>native.MAX_ROWS:raise PendingEdit('Too many mission markers for one live update. Stop Live View before saving these edits, then reopen it.')
            jobs=[]
            requests=[]
            for kind, items in nodes.items():
                name=tags.BLOCKS[kind]
                offset, stride=root_layout()[name]
                header=self.root+offset
                old=self.process.read(header,12)
                jobs.append((header,old,items))
                requests.append((len(items),stride,old[8:],block_definition('reach',name)['max_count']))
            arena=Arena(self,capacity=len(jobs))
            try:
                staged=arena.allocate_many(requests,deadline)
                self.staging.fill([(item.slot,rows) for item,(_,_,rows) in zip(staged,jobs)],deadline)
                writes=[(header,old,item.header) for item,(header,old,_) in zip(staged,jobs)]
                native.exchange(self.session,self.expected,guards+arena.guards,writes+ref_writes,deadline)
                for item,(_,old,_) in zip(staged,jobs):
                    arena.published(item,old)
            finally:
                arena.close(deadline)
        try:
            self.check()
            self.capture(desired,deadline)
        except Exception:
            # Native rows have already changed. The previous Blender baseline
            # cannot be used for another write until the session is reopened.
            self.process.sapien_sync_uncertain=True
            raise
        self.current=desired;self.accepted=edit
        return 'Mission markers updated in Sapien.'
