"""Detached patrol edits and atomic runtime refresh on Sapien's update thread."""
from contextlib import ExitStack, nullcontext
from copy import copy
from dataclasses import replace
from pathlib import Path
import struct
import time

from .sapien_authoring import Memory
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from .sapien_navigation import GroundBindings, floor_sector
from .sapien_reference_frames import FramePublication, read_table
from . import sapien_ai_tree as tree, sapien_sync_native as native
from .reach_model import quote
from ..tags import scenario_patrols as tags
from ..tags.scenario_navigation import MovingGroundPoint
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_floor_points import SurfaceLookup, has_moving_surface


class Patrols(Memory):
    def __init__(self,session,root,source,deadline):
        super().__init__(session);native.require_ready(self.process)
        self.root_path,self.source=Path(root),source
        self.layout=Layout();self.staging=object.__new__(Staging);self.staging.owner,self.staging.strings=self,{'':0}
        with read_only_tags():self.document=ScenarioDocument(self.root_path/source,tags_root=self.root_path,game='reach',must_exist=True)
        self.current=tags.catalog(self.document);self.accepted=None;self.prepared={};self.documents={}
        self.aliases={'objective':{},'squad':{}}
        state=getattr(session,'sapien_authoring_state',{})
        self.objectives=state.get('objectives');self.ai=state.get('ai')
        self.squad_keys={s['fields']['name']:s['key'] for s in self.ai.model['squads']} if self.ai else {}
        self.capture(deadline)
        if self.objectives:self.objectives.patrols=self

    def alias(self,kind,before,after):
        values=self.aliases[kind]
        for key,value in list(values.items()):
            if value==before:values[key]=after
        values[before]=after

    def objective_refs(self,before,after,*,mapping=None,previous_mapping=None):
        """Plan patrol selectors in the same transaction as objective compaction."""
        from ..tags.scenario_objective_structure import maps
        mapping,_=maps(after) if mapping is None else mapping;writes=[];updates={};guards=list(self.guards)
        for node,p in zip(self.nodes,self.current.rows):
            for child,point in zip(node.children[('points',)],p.points):
                index=next((i for i,o in enumerate(before) if o['name']==point.objective and not o.get('deleted')),-1)
                if index<0:continue
                if previous_mapping is not None:
                    native_index=previous_mapping[0][index]
                    index=next((i for i,n in mapping.items() if n==native_index and n>=0),-1)
                if not 0<=index<len(after) or after[index].get('deleted'):raise PendingEdit('Remove the objective from its patrol destinations before deleting it.')
                target=mapping[index];old=bytes(child.raw[:2]);new=struct.pack('<h',target)
                if old!=new:writes.append((child.address,old,new))
                updates[point.uid]=after[index]['name']
        return writes,guards,updates

    def objective_ack(self,updates,deadline):
        rows=[]
        for p in self.current.rows:
            points=[]
            for q in p.points:
                name=updates.get(q.uid,q.objective)
                if name!=q.objective:self.alias('objective',q.objective,name)
                points.append(replace(q,objective=name))
            rows.append(replace(p,points=tuple(points)))
        self.current=replace(self.current,rows=tuple(rows))
        if hasattr(self,'owned'):del self.owned
        self.capture(deadline)

    def guard_squads(self,desired):
        keys={s['key'] for s in desired['squads']}
        for p in self.current.rows:
            for name in p.squads:
                if name and self.squad_keys.get(name) not in keys:raise PendingEdit('Remove the squad from its patrol before deleting it.')

    def squad_ack(self,deadline):
        if not self.ai:return
        names={s['key']:s['fields']['name'] for s in self.ai.model['squads']}
        changes={name:names[k] for name,k in self.squad_keys.items() if k in names and names[k]!=name}
        for a,b in changes.items():self.alias('squad',a,b)
        self.current=replace(self.current,rows=tuple(replace(p,squads=tuple(changes.get(n,n) for n in p.squads)) for p in self.current.rows))
        self.squad_keys={s['fields']['name']:s['key'] for s in self.ai.model['squads']}
        if hasattr(self,'owned'):del self.owned
        self.capture(deadline)

    def effective(self,edit):
        rows=[]
        for p in edit.after.rows:
            old=next((r for r in edit.before.rows if r.uid==p.uid),None)
            if old is None and self.accepted:old=next((r for r in self.accepted.after.rows if r.uid==p.uid),None)
            points=[]
            for q in p.points:
                prior=next((x for x in old.points if x.uid==q.uid),None) if old else None
                name=self.aliases['objective'].get(q.objective,q.objective) if prior and prior.objective==q.objective else q.objective
                points.append(replace(q,objective=name))
            squads=tuple(self.aliases['squad'].get(n,n) if old and n in old.squads else n for n in p.squads)
            rows.append(replace(p,points=tuple(points),squads=squads))
        return tags.Edit(edit.before,replace(edit.after,rows=tuple(rows)))

    def capture(self,deadline):
        self.staging.intern([p.name for p in self.current.rows],deadline)
        addresses,guards=self.block(self.root+0x3b0,44,16)
        nodes=[tree.read(self,a,'squad_patrol_block',guards) for a in addresses]
        if len(nodes)!=len(self.current.rows):raise PendingEdit('Patrol definitions changed outside Blender. Reload Live View.')
        for node,p in zip(nodes,self.current.rows):
            if struct.unpack_from('<I',node.raw)[0]!=self.staging.strings[p.name]:raise PendingEdit('Patrol names changed outside Blender. Reload Live View.')
        if tags.used_frames(self.current):
            table, _, _ = read_table(self)
            for p, node in zip(self.current.rows, nodes, strict=True):
                for t, child in zip(p.transitions, node.children[('transitions',)], strict=True):
                    for w, item in zip(t.waypoints, child.children[('waypoints',)], strict=True):
                        frame = tags.waypoint_frame(self.current, w)
                        if frame is not None:
                            slot, = struct.unpack_from('<h', item.raw, 12)
                            if not 0 <= slot < len(table) or table[slot] != frame:
                                raise PendingEdit('A waypoint reference frame changed in Sapien. Reload Live View.')
        # Full owned bytes are compared again before commit. Keep the previous
        # capture to reject edits from Sapien, rather than adopt them silently.
        signature=tuple((a,b) for a,b in guards)
        if hasattr(self,'owned') and self.owned!=signature:raise PendingEdit('Patrol definitions changed in Sapien. Reload Live View from Blender.')
        self.owned=signature;self.guards,self.nodes=guards,nodes

    def disabled(self,deadline):
        p=self.process;scratch=p.sapien_sync_callback+native.SCRATCH+0x900
        self.staging.operations([(21,scratch,0,0,0)],deadline)
        pool=struct.unpack('<Q',p.read(scratch,8))[0];raw=p.read(pool,0x58)
        stride=struct.unpack_from('<Q',raw,0x20)[0];count=struct.unpack_from('<I',raw,0x44)[0];data=struct.unpack_from('<Q',raw,0x50)[0]
        if stride!=0x6c4 or count>16 or not raw[0x31]:raise PendingEdit('Unexpected native patrol pool.')
        return {row.uid for i,row in enumerate(self.current.rows) if i<count and struct.unpack('<H',p.read(data+i*stride+2,2))[0]&1}

    def bind_waypoint(self, waypoint, frame, lookup, ground):
        position = waypoint.position
        if frame is not None:
            transform = ground.transform(frame)
            if transform is None:
                raise PendingEdit('The waypoint’s reference-frame object or model node is inactive.')
            if has_moving_surface(lookup.document, frame):
                request = MovingGroundPoint(frame, position, waypoint.sector_bsp, -1)
                binding = ground.moving(lookup, request)
                if binding is None or waypoint.bsp not in (-1, binding[0]):
                    raise PendingEdit('Place the waypoint on a walkable surface of its reference-frame node.')
                return binding[:2]
            # For a node without its own compiled sectors, verify the world
            # floor under the current transformed waypoint.
            position = transform.point(position, to_world=True)
        hit = floor_sector(self.session, (*position[:2], position[2]+.2), .75, ground.deadline, self.expected)
        if not lookup.check(hit, waypoint.bsp):
            raise PendingEdit('A waypoint has no walkable sector. Move it onto loaded game geometry.')
        return hit.bsp, hit.sector

    def apply(self,edit,client,deadline,*,action=None):
        self.check()
        native.require_ready(self.process)
        if edit==self.accepted and action is None:return ''
        before=edit.before
        base_key = before.revision, before.frames
        if base_key not in self.documents:
            try:
                with read_only_tags(),ScenarioDocument(self.root_path/self.source,tags_root=self.root_path,game='reach',must_exist=True) as saved:
                    tags.validate(edit,tags.catalog(saved,before));self.documents[base_key]=saved.tag.write_to_bytes()
            except ValueError as exc:raise PendingEdit(str(exc)) from exc
        doc=copy(self.document);doc._tag=doc.api.TagFile.read_from_bytes(self.documents[base_key])
        if not before.frames or not edit.after.frames:
            saved_frames = tags.reference_frames.catalog(doc)
            before = replace(before, frames=before.frames or saved_frames)
            edit = replace(edit, before=before, after=replace(edit.after, frames=edit.after.frames or saved_frames))
        if self.accepted is None:
            if tags.values(before)!=tags.values(self.current):raise PendingEdit('Patrols in Blender differ from the loaded scenario. Reload Live View.')
            self.current=before
        bindings={}
        current={w.uid:w for p in self.current.rows for t in p.transitions for w in t.waypoints}
        try:
            with read_only_tags(),ExitStack() as stack:
                lookup=SurfaceLookup(doc,stack)
                ground = GroundBindings(self, deadline)
                for patrol in edit.after.rows:
                    for transition in patrol.transitions:
                        for w in transition.waypoints:
                            previous=current.get(w.uid)
                            if previous and tags.waypoint_pose(edit.after,w)==tags.waypoint_pose(self.current,previous):
                                bindings[w.uid]=self.prepared.get(w.uid,(previous.sector_bsp,previous.sector));continue
                            frame = tags.waypoint_frame(edit.after, w)
                            if w.frame != -1 and frame is None:
                                raise PendingEdit('The waypoint’s reference frame is unavailable.')
                            bindings[w.uid] = self.bind_waypoint(w, frame, lookup, ground)
            namespaces=None
            if self.objectives and self.ai:
                from .sapien_objective_tree import normalized
                namespaces=(self.ai.live_names(),tuple(o['name'] for o in self.objectives.tree.slots.names()))
            result=tags.stage(doc,self.effective(edit),bindings=bindings,namespaces=namespaces)
        except (ValueError,KeyError,IndexError) as exc:raise PendingEdit(str(exc)) from exc
        desired=result.catalog
        changed=tags.values(self.current,framed=True)!=tags.values(desired,framed=True)
        if changed:
            self.capture(deadline)
            nodes=[tree.from_tag(self.layout,r,'squad_patrol_block') for r in tags.block(doc.tag.root(),tags.BLOCK)]
            indices = sorted({w.frame for p in desired.rows for t in p.transitions for w in t.waypoints
                              if tags.waypoint_frame(desired, w) is not None})
            frame_plan = None
            if indices:
                frame_plan = FramePublication(self, tuple(desired.frames[i] for i in indices),
                                              may_add=tags.used_frames(edit.after)-set(before.frames))
                slots = dict(zip(indices, frame_plan.slots, strict=True))
                for node in nodes:
                    for t in node.children[('transitions',)]:
                        for w in t.children[('waypoints',)]:
                            index, = struct.unpack_from('<h', w.raw, 12)
                            struct.pack_into('<h', w.raw, 12, slots.get(index, index))
            disabled=self.disabled(deadline);mask=sum(1<<i for i,p in enumerate(desired.rows) if p.uid in disabled)
            p=self.process;header=self.root+0x3b0;old=p.read(header,12)
            arena=Arena(self,capacity=1)
            try:
                staged=arena.allocate(len(nodes),44,old[8:],deadline,limit=16)
                self.staging.fill([(staged.slot,nodes)],deadline)
                with frame_plan.stage(deadline) if frame_plan else nullcontext():
                    writes = [(header,old,staged.header)]
                    guards = native.pack_guards(self.guards)+arena.guards
                    if frame_plan:
                        guards.extend(frame_plan.guards)
                        if frame_plan.write:
                            writes.append(frame_plan.write)
                    native.exchange(self.session,self.expected,guards,writes,deadline,patrol_mask=mask,
                                    frame_append=frame_plan.append if frame_plan else None)
                    if frame_plan:
                        frame_plan.published = True
                    arena.published(staged,old)
            finally:
                arena.close(deadline)
        try:
            if changed:
                self.check();self.current=desired;del self.owned
            self.capture(deadline)
            if self.ai:
                from .sapien_ai_references import References
                self.ai.references=References(self.ai,relocated_patrols=self.ai.references)
        except Exception:
            if changed:self.process.sapien_sync_uncertain=True
            raise
        self.prepared=bindings;self.accepted=edit
        if action:
            verb,uid=action;row=next((p for p in self.current.rows if p.uid==uid),None)
            if row is None:raise PendingEdit('The selected patrol no longer exists.')
            def request(expr):return client.request(expr,max(.001,deadline-time.monotonic()))
            if verb=='PLACE':
                for squad in row.squads:
                    if squad:
                        # Do not erase actors when previewing a patrol already in play.
                        if request(f'(ai_living_count {quote(squad)})').value==0:request(f'(ai_place {quote(squad)})')
            elif verb in ('ENABLE','DISABLE'):request(f'(ai_squad_patrol_enable {quote(row.name)} {"true" if verb=="ENABLE" else "false"})')
        return 'Patrols updated in Sapien; actors preserved.'
