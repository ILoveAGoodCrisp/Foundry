"""Blender-owned Reach cue blocks; Sapien rebuilds generated cues atomically."""
from copy import copy
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import struct

from .sapien_authoring import Memory
from .sapien_objective_tree import Layout, PendingEdit, normalized
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from . import sapien_ai_tree as tree, sapien_sync_native as native
from ..tags import scenario_cues as tags
from ..tags.scenario_ai import block, value
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


def sample_frames(writer, requests, deadline):
    from .sapien_reference_frames import read_table, sample
    layout, _, _ = read_table(writer)
    for i, frame in requests:
        pending = tags.draft_frame(i)
        if (pending != frame if pending is not None else frame not in layout):
            raise ValueError('The cue anchor in Sapien changed. Reload AI Placements.')
    return sample(writer.session, writer.expected, (frame for _, frame in requests), deadline, require_anchor=True)


def reference_guards(owner,after):
    """Cue literals are string IDs, so surviving references need no remapping.

    Guard the live compiled syntax too: scripts may have been compiled since
    Blender's disk baseline was loaded. Removal/rename requires an explicit
    script update and compilation first; authoring never compiles implicitly.
    """
    surviving={c.name for c in after.rows}
    names={c.name for c in owner.current.rows if c.name not in surviving}
    if not names:return []
    identifiers={owner.staging.strings[n] for n in names}
    p=owner.process;address=p.base+0x4770ce0;pointer=p.read(address,8)
    pool=struct.unpack('<Q',pointer)[0];header=p.read(pool,0x58)
    count=struct.unpack_from('<I',header,0x44)[0];data=struct.unpack_from('<Q',header,0x50)[0]
    if struct.unpack_from('<Q',header,0x20)[0]!=24 or not header[0x31] or count>65536 or data<0x10000:
        raise PendingEdit('Unexpected Sapien script table layout.')
    guards=[(address,pointer),(pool+0x44,header[0x44:0x48]),(pool+0x50,header[0x50:0x58])]
    payload=p.read(data,count*24) if count else b''
    for i in range(count):
        raw=payload[i*24:(i+1)*24];kind,flags=struct.unpack_from('<HH',raw,4)
        if struct.unpack_from('<H',raw)[0] and kind==11 and flags&1 and not flags&20:
            if struct.unpack_from('<I',raw,16)[0] in identifiers:
                raise PendingEdit('A live compiled script still uses this cue name. Update and compile its references separately before renaming or deleting it.')
            guards.append((data+i*24,raw))
    return guards


class Cues(Memory):
    def __init__(self,session,root,source,deadline):
        super().__init__(session);native.require_ready(self.process)
        self.root_path,self.source=Path(root),source
        with read_only_tags():self.document=ScenarioDocument(self.root_path/source,tags_root=root,game='reach',must_exist=True)
        self.current=tags.catalog(self.document);self.accepted=None;self.prepared=None;self.aliases={};self.preview={};self.locations={}
        self.documents={self.current.revision:self.document.tag.write_to_bytes()}
        self.squad_names=tuple(value(r,'name') for r in block(self.document.tag.root(),'squads'))
        self.layout=Layout();self.staging=object.__new__(Staging);self.staging.owner,self.staging.strings=self,{'':0}
        self.objectives=getattr(session,'sapien_authoring_state',{}).get('objectives')
        self.capture();self.verify_initial(deadline)
        self.slot_ids={uid:(('FULL','QUICK')[kind],index) for uid,(_,kind,index) in self.indices().items()}
        self.slot_count=len(self.block(self.root+0x3bc,160,256)[0])
        if self.objectives:self.objectives.cues=self

    def capture(self):
        guards=[];nodes={}
        for kind,(_,at,definition) in tags.BLOCKS.items():
            rows,more=self.block(self.root+at,self.layout.schema['structs'][definition]['size'],256);guards.extend(more)
            nodes[kind]=[tree.read(self,a,definition,guards) for a in rows]
        self.nodes,self.guards=nodes,guards

    def verify_initial(self,deadline):
        expected={kind:[tree.from_tag(self.layout,r,definition) for r in block(self.document.tag.root(),name)]
                  for kind,(name,_,definition) in tags.BLOCKS.items()}
        def names(n):return [*n.strings.values(),*(s for rows in n.children.values() for child in rows for s in names(child))]
        self.staging.intern([s for rows in expected.values() for n in rows for s in names(n)],deadline)
        def compare(a,b):
            for path,at,length,spec in tree.fields(self.layout,a.definition):
                if path[-1]=='cue definition index' or spec['type'] in {'pad','skip'}:continue
                if spec['type']=='block':
                    if len(a.children[path])!=len(b.children[path]):raise PendingEdit('Loaded cue payloads differ from disk. Reload Live View.')
                    for x,y in zip(a.children[path],b.children[path]):compare(x,y)
                else:
                    raw=struct.pack('<I',self.staging.strings[b.strings.get(at,'')]) if spec['type']=='string_id' else b.raw[at:at+length]
                    if a.raw[at:at+length]!=raw:raise PendingEdit('Loaded cue settings differ from disk. Reload Live View.')
        for kind in tags.BLOCKS:
            if len(self.nodes[kind])!=len(expected[kind]):raise PendingEdit('Loaded cue counts differ from disk. Reload Live View.')
            for a,b in zip(self.nodes[kind],expected[kind]):compare(a,b)

    def effective(self,edit):
        rows=[]
        for c in edit.after.rows:
            old=next((r for r in edit.before.rows if r.uid==c.uid),None)
            tasks=tuple(dict.fromkeys(self.aliases.get(pair,pair) if old and pair in old.tasks
                                      and (c.uid, pair) not in edit.resolved_tasks else pair for pair in c.tasks))
            rows.append(replace(c,tasks=tasks))
        return replace(edit, after=replace(edit.after,rows=tuple(rows)))

    def objective_refs(self,before,after,*,mapping=None,previous_mapping=None):
        """Keep cue task selectors in the objective writer's atomic commit."""
        updated=tags.remap_tasks(tags.Edit(self.current,self.current),before,after).after if previous_mapping is None else self.current
        from ..tags.scenario_objective_structure import maps
        om,tm=maps(after) if mapping is None else mapping
        pairs={(o['name'],t['fields']['tag_name']):(om[oi],tm[oi][ti]) for oi,o in enumerate(after)
               for ti,t in enumerate(o['tasks']) if om[oi]>=0 and tm[oi][ti]>=0}
        if previous_mapping is not None:
            old_om,old_tm=previous_mapping
            old={(o['name'],t['fields']['tag_name']):(old_om[oi],old_tm[oi][ti]) for oi,o in enumerate(before)
                 for ti,t in enumerate(o['tasks']) if old_om[oi]>=0 and old_tm[oi][ti]>=0}
            reverse={native:pair for pair,native in pairs.items()}
            updated=replace(self.current,rows=tuple(replace(c,tasks=tuple(reverse.get(old.get(pair),pair) for pair in c.tasks)) for c in self.current.rows))
        writes=[]
        for kind in tags.BLOCKS:
            rows=[r for r in updated.rows if r.kind==kind]
            for n,c in zip(self.nodes[kind],rows):
                path=('distribution','tasks') if kind=='FULL' else ('tasks',)
                for child,pair in zip(n.children[path],c.tasks):
                    if pair not in pairs:raise PendingEdit('Remove this cue’s task assignment before deleting its target.')
                    raw=struct.pack('<hh',*pairs[pair]);old=bytes(child.raw)
                    if raw!=old:writes.append((child.address,old,raw))
        return writes,list(self.guards),updated

    def objective_ack(self,updated,deadline):
        for before,after in zip(self.current.rows,updated.rows):
            for a,b in zip(before.tasks,after.tasks):
                if a==b:continue
                self.aliases={k:b if v==a else v for k,v in self.aliases.items()};self.aliases[a]=b
        self.current=updated;self.capture()
        if self.accepted:self.prepare(self.accepted.after,deadline)

    def prepare(self,desired,deadline,refresh=True):
        self.capture()
        addresses,generated_guards=self.block(self.root+0x3bc,160,256)
        indices=self.indices()
        actual={c.uid:(c.kind,indices[c.uid][2]) for c in self.current.rows}
        if any(not 0<=i<len(addresses) for _,i in actual.values()):raise ValueError('Sapien did not rebuild every authored cue.')
        # Other authoring operations may explicitly reset AI and regenerate
        # compact indices. Adopt those bindings before the next cue edit.
        if len(addresses)!=self.slot_count or any(self.slot_ids.get(k)!=v for k,v in actual.items()):
            self.slot_ids=actual;self.slot_count=len(addresses)
        combat={};inactive=[]
        unresolved = set()
        anchor_poses = {}
        for c in desired.rows:
            i=indices[c.uid][2];address=addresses[i]
            # Reach's full-cue expander clears "not initially placed".
            # Repair that derived flag after initial/structural expansion;
            # normal preview activation leaves the authored flag unchanged.
            if c.kind=='FULL':
                header=self.process.read(address,8);flag=(header[4]&~1)|int(c.flag)
                if header[4]!=flag:
                    native.exchange(self.session,self.expected,[*generated_guards,(address,header)],
                                    [(address+4,header[4:5],bytes([flag]))],deadline)
                    if c.flag and self.preview.get(c.uid)!=1:inactive.append(c.uid)
            rows,payload_guards=self.block(address+0x90,44,1)
            if not rows:continue
            # AI reset expands definitions while AI is temporarily inactive,
            # leaving combat sectors unset. Repeat its normal postprocess once
            # initialization has finished, on Sapien's editor thread.
            if refresh:self.staging.operations([(26,i,self.expected[1][1],0,0)],deadline)
            raw=self.process.read(rows[0],44)
            # Cue grounding updates BSP/sector but leaves the cluster copied
            # from the template (or NONE for a new full cue). Resolve it at the
            # current position, so AI visibility tests use the correct cluster.
            position = c.position
            if c.frame >= 0:
                if c.frame not in anchor_poses:
                    try:
                        frame = tags.frame_identity(desired, c.frame, desired.frames)
                        anchor_poses[c.frame] = sample_frames(self, ((c.frame, frame),), deadline).get(frame)
                    except ValueError:
                        anchor_poses[c.frame] = None
                anchor = anchor_poses[c.frame]
                position = anchor.point(c.position, to_world=True) if anchor else None
            key = position, c.bsp
            if c.frame == -1 and key in self.locations:
                bsp, sector, cluster = self.locations[key]
            else:
                from .sapien_navigation import floor_sector
                hit = floor_sector(self.session, (*position[:2], position[2]+.2), .6, deadline, self.expected) if position else None
                bsp, sector, cluster = (hit.bsp, hit.sector, hit.cluster) if hit else (-1, -1, -1)
                if c.frame == -1:
                    self.locations[key] = bsp, sector, cluster
            # A missing/ambiguous ray must not erase an existing binding.
            if cluster < 0 or (bsp,sector) != struct.unpack_from('<hh',raw,24):
                unresolved.add(c.uid)
                cluster = struct.unpack_from('<h',raw,22)[0]
            if struct.unpack_from('<h',raw,22)[0]!=cluster:
                native.exchange(self.session,self.expected,[*generated_guards,*payload_guards,(rows[0],raw)],[(rows[0]+22,raw[22:24],struct.pack('<h',cluster))],deadline)
                raw=raw[:22]+struct.pack('<h',cluster)+raw[24:]
            combat[c.uid]=dict(position=struct.unpack_from('<3f',raw),normal=struct.unpack_from('<2f',raw,28),facing=struct.unpack_from('<f',raw,36)[0])
            combat[c.uid].update(zip(('reference frame','structure bsp'),struct.unpack_from('<2h',raw,12)))
            combat[c.uid].update(zip(('area','cluster index','bsp index','sector index'),struct.unpack_from('<4h',raw,20)))
        ground_frames = {}
        if any(location['reference frame'] >= 0 for location in combat.values()):
            from .sapien_reference_frames import read_table
            layout, _, _ = read_table(self)
            ground_frames = {uid: layout[index].pack().hex() if index < len(layout) else ''
                             for uid, location in combat.items() if (index := location['reference frame']) >= 0}
        self.prepared=dict(values=tags.values(desired),combat=combat,unresolved=unresolved,ground_frames=ground_frames)
        navigation=getattr(self.session,'sapien_authoring_state',{}).get('navigation')
        if navigation:navigation.capture_external(replace_definition='combat_cue_payload_block_struct')
        for uid in inactive:self.inspect(uid,deadline,2,remember=False)
        if refresh:
            for uid,mode in tuple(self.preview.items()):
                if any(c.uid==uid for c in self.current.rows):self.inspect(uid,deadline,mode,remember=False)

    def indices(self):
        result={}
        for kind,nodes in self.nodes.items():
            rows=[c for c in self.current.rows if c.kind==kind]
            for ordinal,(cue,node) in enumerate(zip(rows,nodes)):
                index=struct.unpack_from('<i',node.raw,156 if kind=='FULL' else 56)[0]
                result[cue.uid]=(ordinal,0 if kind=='FULL' else 1,index)
        return result

    def inspect(self,uid,deadline,action=0,remember=True):
        """Inspect native effect recipients; preview never changes authored data."""
        from .sapien_cue_native import MAX_RECEIVERS
        self.check()
        cue=next((r for r in self.current.rows if r.uid==uid),None)
        if cue is None:raise PendingEdit('Select a cue that has finished syncing.')
        _,kind,index=self.indices()[uid]
        addresses,guards=self.block(self.root+0x3bc,160,256)
        if not 0<=index<len(addresses):raise PendingEdit('Cue definitions are rebuilding; try again.')
        header=self.process.read(addresses[index],8)
        if bool(header[5])!=bool(kind):raise PendingEdit('Cue definition changed outside Blender. Reload Live View.')
        guards.append((addresses[index],header))
        if action==3:
            self.preview.pop(uid,None)
            action=1 if tags.initially_placed(cue) else 2
            remember=False
        if action not in (0,1,2,4):raise ValueError('Unknown cue preview action')
        buffer=self.process.sapien_sync_callback+native.CUE_DATA+0x2000
        operations=[(27,index,4,buffer,0)] if action==2 else []
        native.exchange(self.session,self.expected,guards,[],deadline,operations=operations+[(27,index,action,buffer,0)])
        raw=self.process.read(buffer,32+MAX_RECEIVERS*24)
        handle,effect,count,flags=struct.unpack_from('<4I',raw)
        if count>MAX_RECEIVERS:raise ValueError('Unexpected cue receiver count')
        if action in (1,2) and remember and flags&1:self.preview[uid]=action
        receivers=tuple(dict(zip(('actor','unit','squad','x','y','z'),struct.unpack_from('<III3f',raw,32+i*24))) for i in range(count))
        ai=getattr(self.session,'sapien_authoring_state',{}).get('ai')
        names=ai.live_names() if ai else self.squad_names
        for receiver in receivers:
            index=receiver['squad']
            if index<len(names):receiver['squad_name']=names[index]
        return dict(uid=uid,name=cue.name,available=bool(flags&1),active=effect!=0xffffffff,
                    truncated=bool(flags&2),invalid=bool(flags&4),receivers=receivers,
                    preview=self.preview.get(uid,0),tasks=cue.tasks)

    def document_for(self,revision):
        if revision not in self.documents:
            with read_only_tags(),ScenarioDocument(self.root_path/self.source,tags_root=self.root_path,game='reach',must_exist=True) as doc:
                if tags.catalog(doc).revision!=revision:raise PendingEdit('AI cues changed on disk. Reload cue editing.')
                self.documents[revision]=doc.tag.write_to_bytes()
        doc=copy(self.document);doc._tag=doc.api.TagFile.read_from_bytes(self.documents[revision]);return doc

    def confirm_ground(self, edit):
        if not self.prepared or not self.prepared.get('unresolved'):
            return
        old = {c.uid: c for c in edit.before.rows}
        for c in edit.after.rows:
            prior = old.get(c.uid)
            if (c.uid in self.prepared['unresolved'] and (c.frame >= 0 or prior and prior.frame >= 0)
                    and (not prior or tags.pose(c) != tags.pose(prior) or tags.distribution_changes(prior, c) is None)):
                raise PendingEdit(f'Load the anchor and place {c.name} on a reachable surface, then retry cue sync.')

    def apply(self,edit,deadline):
        self.check()
        native.require_ready(self.process)
        if edit==self.accepted:return ''
        if self.accepted is None and edit.before.revision==self.current.revision:
            loaded=tuple(c.uid for c in self.current.rows);authored=tuple(c.uid for c in edit.before.rows)
            if loaded!=authored:
                # A saved .blend keeps its marker IDs while a fresh Sapien
                # session numbers the same cues by authored file row.
                baseline=tags.catalog(self.document,template_names=edit.before.templates)
                if tags.values(baseline)!=tags.values(edit.before) or len(set(authored))!=len(authored):
                    raise PendingEdit('Saved cue identities differ from the loaded scenario. Reload cue editing.')
                keys=dict(zip(loaded,authored))
                self.current=replace(self.current,rows=tuple(replace(c,uid=keys[c.uid]) for c in self.current.rows))
                self.slot_ids={keys[uid]:slot for uid,slot in self.slot_ids.items()}
                self.preview={keys.get(uid,uid):mode for uid,mode in self.preview.items()}
        effective=self.effective(edit)
        if tags.values(effective.after)==tags.values(self.current):
            self.prepare(edit.after,deadline)
            self.confirm_ground(edit)
            self.accepted=edit
            return ''
        doc=self.document_for(edit.before.revision)
        baseline=tags.catalog(doc,template_names=edit.before.templates)
        available=baseline
        placements = getattr(self.session, 'sapien_authoring_state', {}).get('placements')
        if placements:
            from .sapien_palettes import AI_CATEGORIES
            manager = placements.palette_loader
            needed = [(AI_CATEGORIES[kind], path + '.' + kind) for kind, path in tags.added_filters(effective, effective.before)]
            waiting = manager.pending(needed)
            if waiting:
                raise PendingEdit(f'Wait for the AI palette to load {waiting[0][1]} before applying this cue filter.')
            live = manager.ai_paths()
            available = replace(available, characters=tags.palette_names(live['character'], 'character', effective.after.characters),
                                weapons=tags.palette_names(live['weapon'], 'weapon', effective.after.weapons))
        if self.objectives:
            objects=self.objectives.tree.slots.names();rows=block(doc.tag.root(),'ai objectives');rows.clear()
            for o in objects:
                row=rows[rows.add()];row.field('name').set(o['name']);tasks=block(row,'tasks')
                for t in o['tasks']:tasks[tasks.add()].field('name').set(t)
            available=replace(available,tasks=tags.task_names(doc))
        try:tags.stage(doc,effective,baseline=baseline,preparing=True,available=available)
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        try:tags.guard_names(doc,tags.Edit(self.current,effective.after))
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        script_guards=reference_guards(self,effective.after)
        # Tag rows and the running session can append shared frames in a
        # different order. Project the staged cue fields by object/node identity.
        from .sapien_reference_frames import FramePublication
        frame_plan = None
        local_rows = [row for name, _, _ in tags.BLOCKS.values() for row in block(doc.tag.root(), name)
                      if value(row, 'reference frame') >= 0]
        if local_rows:
            table = tags.scenario_reference_frames.catalog(doc)
            used = sorted({value(row, 'reference frame') for row in local_rows})
            if used[-1] >= len(table):
                raise PendingEdit('A cue reference frame is missing from the scenario. Reload AI Placements.')
            may_add = {f for c in effective.after.rows if (f := tags.draft_frame(c.frame)) is not None}
            frame_plan = FramePublication(self, tuple(table[i] for i in used), may_add=may_add)
            slots_by_frame = dict(zip(used, frame_plan.slots, strict=True))
            for row in local_rows:
                row.field('reference frame').set(slots_by_frame[value(row, 'reference frame')])
        for address,raw in self.guards:
            if self.process.read(address,len(raw))!=raw:raise PendingEdit('AI cues changed in Sapien. Reload from Blender before editing.')
        from .sapien_cue_slots import allocate
        try:slots,count=allocate(self.slot_ids,effective.after.rows,self.slot_count)
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        previous={c.uid:c for c in self.current.rows};wanted={c.uid for c in effective.after.rows}
        generated,guards=self.block(self.root+0x3bc,160,256)
        if len(generated)!=self.slot_count:raise PendingEdit('Cue runtime layout changed; reload Live View.')
        updates=[]
        for before in self.current.rows:
            if before.uid not in wanted:updates.append((0,2,2,self.slot_ids[before.uid][1],0))
        for kind in tags.BLOCKS:
            for ordinal,after in enumerate(c for c in effective.after.rows if c.kind==kind):
                before=previous.get(after.uid)
                if before==after:continue
                index=slots[after.uid][1];mode=self.preview.get(after.uid,0)
                if before:
                    snapshot=self.inspect(before.uid,deadline)
                    if not mode and tags.initially_placed(before)==tags.initially_placed(after) and snapshot['available']:
                        mode=1 if snapshot['active'] else 2
                updates.append((ordinal,0 if kind=='FULL' else 1,mode,index,int(after.flag) if kind=='FULL' else 0))
        # New indices are appended in order; existing and retired indices never
        # move, including after source block compaction and undo across Save.
        updates.sort(key=lambda u:u[3])
        for _,_,_,index,_ in updates:
            if index<len(generated):guards.append((generated[index],self.process.read(generated[index],8)))
        guards=native.pack_guards([*self.guards,*guards,*script_guards])
        if len(guards)+3*len(tags.BLOCKS)>native.MAX_ROWS:
            raise PendingEdit('Cue references exceed the live transaction limit. Save Scenario Tag and reload Live View.')
        jobs=[]
        for kind,(name,at,definition) in tags.BLOCKS.items():
            header=self.root+at;old=self.process.read(header,12)
            rows=[tree.from_tag(self.layout,r,definition) for r in block(doc.tag.root(),name)]
            for node,cue in zip(rows,(c for c in effective.after.rows if c.kind==kind)):
                struct.pack_into('<i',node.raw,156 if kind=='FULL' else 56,slots[cue.uid][1])
            stride=self.layout.schema['structs'][definition]['size']
            jobs.append((header,old,rows,stride))
        arena=Arena(self,capacity=len(jobs))
        try:
            staged=arena.allocate_many(((len(rows),stride,old[8:],256) for _,old,rows,stride in jobs),deadline)
            self.staging.fill([(item.slot,rows) for item,(_,_,rows,_) in zip(staged,jobs)],deadline)
            writes=[(header,old,item.header) for item,(header,old,_,_) in zip(staged,jobs)]
            with frame_plan.stage(deadline) if frame_plan else nullcontext():
                all_guards = guards + arena.guards
                if frame_plan:
                    all_guards.extend(frame_plan.guards)
                    if frame_plan.write:
                        writes.append(frame_plan.write)
                native.exchange(self.session,self.expected,all_guards,writes,deadline,cue_updates=updates,
                                frame_append=frame_plan.append if frame_plan else None)
                if frame_plan:
                    frame_plan.published = True
                for item,(_,old,_,_) in zip(staged,jobs):arena.published(item,old)
        finally:
            arena.close(deadline)
        try:
            self.check()
            self.slot_ids,self.slot_count=slots,count
            self.current=effective.after
            self.accepted=None
            self.prepare(edit.after,deadline,refresh=False)
            changed_indices={u[3] for u in updates}
            for uid,(_,_,index) in self.indices().items():
                if index in changed_indices:self.inspect(uid,deadline,4,remember=False)
        except Exception:
            self.process.sapien_sync_uncertain=True
            raise
        self.confirm_ground(edit)
        self.accepted=edit
        return 'AI cues updated; running AI preserved.'
