"""Objective/task identities survive file compaction and Blender history."""
from copy import deepcopy
from hashlib import sha256
import struct

from ..tags import scenario_objective_edits as tags
from .sapien_objective_tree import InitialAssignment, PendingEdit
from uuid import uuid4


def token(model):return sha256(tags.encode(model).encode()).hexdigest()


class Slots:
    def __init__(self, model):
        self.counts=[len(o['tasks']) for o in model]
        self.nonce=uuid4().hex[:10]
        self.spaces={token(model):[(i,list(range(n))) for i,n in enumerate(self.counts)]}
        self.current=deepcopy(model);self.source=token(model)
        self.current_space=deepcopy(self.spaces[self.source]);self.history={}

    def maps(self, model=None):
        model=self.current if model is None else model
        om={};tm={}
        for i,o in enumerate(model):
            ni,tasks=self.current_space[i]
            om[i]=-1 if o.get('deleted') else ni
            tm[i]={j:-1 if o.get('deleted') or t.get('deleted') else tasks[j] for j,t in enumerate(o['tasks'])}
        return om,tm

    def logical(self, nodes, model=None):
        model=self.current if model is None else model;om,tm=self.maps(model);result=[]
        for i,o in enumerate(model):
            if om[i]<0:continue
            node=deepcopy(nodes[om[i]])
            node.children['tasks']=[deepcopy(nodes[om[i]].children['tasks'][tm[i][j]])
                                    for j,t in enumerate(o['tasks']) if tm[i][j]>=0]
            result.append(node)
        return result

    def plan(self, baseline, desired):
        result=deepcopy(self);source=token(baseline);stamp=(source,token(desired))
        if source not in result.spaces:
            # Save replaces draft indices with compact file indices.
            om,tm=result.maps()
            result.spaces[source]=[(om[i],[tm[i][j] for j in range(len(o['tasks'])) if tm[i][j]>=0])
                                   for i,o in enumerate(result.current) if om[i]>=0]
        if stamp in result.history:
            space=deepcopy(result.history[stamp])
        else:
            # An Undo can truncate newly appended draft rows. A different
            # subsequent creation must append a fresh native identity, rather
            # than inherit an abandoned branch's retired slot. Exact historical
            # states above still restore their original identities.
            space=([(ni,deepcopy(children[:len(o['tasks'])]))
                    for o,(ni,children) in zip(result.current,result.current_space)]
                   if source==result.source else deepcopy(result.spaces[source]))
            for i,o in enumerate(desired):
                if i>=len(space):space.append((len(result.counts),[]));result.counts.append(0)
                ni,children=space[i]
                for j in range(len(o['tasks'])):
                    if j>=len(children):children.append(result.counts[ni]);result.counts[ni]+=1
        if len(result.counts)>64 or any(n>100 for n in result.counts) or sum(result.counts)>3200:
            raise PendingEdit('Live objective/task slots are full; save and reload Live View')
        result.current=deepcopy(desired);result.current_space=space;result.source=source
        result.history[stamp]=deepcopy(space)
        return result

    def acknowledge(self, desired):self.current=deepcopy(desired)

    def rename_targets(self, targets, previous):
        old=previous.names();new=self.names();result=dict(targets)
        for address,target in targets.items():
            if isinstance(target, InitialAssignment):
                continue
            name,task=target
            oi=next((i for i,o in enumerate(old) if o['name']==name and name),-1)
            if oi<0 or not new[oi]['name']:continue
            ti=next((i for i,t in enumerate(old[oi]['tasks']) if t==task and task),-1)
            if ti>=0 and new[oi]['tasks'][ti]:task=new[oi]['tasks'][ti]
            result[address]=(new[oi]['name'],task)
        return result

    def arrange(self, nodes, desired, previous):
        om,tm=self.maps(desired);result=deepcopy(previous)
        for i,n in enumerate(self.counts):
            if i>=len(result):result.append(None)
        active={om[i] for i in om if om[i]>=0}
        for i,o in enumerate(desired):
            ni,children=self.current_space[i]
            if result[ni] is None:
                result[ni]=deepcopy(nodes[i]);result[ni].children['tasks']=[None]*self.counts[ni]
            tasks=result[ni].children['tasks']
            tasks.extend([None]*(self.counts[ni]-len(tasks)))
            for j,at in enumerate(children):
                if j<len(nodes[i].children['tasks']) and tasks[at] is None:tasks[at]=deepcopy(nodes[i].children['tasks'][j])
        for i,o in enumerate(desired):
            if om[i]<0:continue
            ni=om[i];node=nodes[i];old=result[ni]
            tasks=deepcopy(old.children['tasks']) if old else []
            tasks.extend([None]*(self.counts[ni]-len(tasks)))
            kept=set()
            for j,t in enumerate(o['tasks']):
                if tm[i][j]<0:continue
                at=tm[i][j];task=node.children['tasks'][j];kept.add(at)
                for offset,field in ((74,'parent'),(70,'first_child'),(72,'next_sibling')):
                    struct.pack_into('<h',task.raw,offset,tm[i].get(t[field],-1))
                tasks[at]=task
            for j,task in enumerate(tasks):
                if j not in kept:self.retire_task(task)
            node.children['tasks']=tasks
            struct.pack_into('<h',node.raw,20,tm[i].get(o['first'],-1))
            opposition=[]
            for child,entry in zip(node.children['opposing objectives'],o['settings']['opposing']):
                target=om.get(entry['objective'],-1)
                if target>=0:struct.pack_into('<h',child.raw,0,target);opposition.append(child)
            node.children['opposing objectives']=opposition
            result[ni]=node
        for i,node in enumerate(result):
            if i in active:continue
            # The engine scans objective names even for the empty-string
            # "clear objective" command. A zero name would shadow NONE.
            node.strings[0]=f'_nwo_retired_{self.nonce}_{i}'
            struct.pack_into('<hh',node.raw,18,-1,-1)
            node.children['opposing objectives']=[]
            for task in node.children['tasks']:self.retire_task(task)
        return result

    @staticmethod
    def retire_task(task):
        if task is None:raise PendingEdit('Missing retired objective/task definition')
        task.strings[64]=''
        struct.pack_into('<hhh',task.raw,70,-1,-1,-1)
        task.children['areas']=[]

    def names(self):
        om,tm=self.maps();result=[dict(name='',tasks=['']*n) for n in self.counts]
        for i,o in enumerate(self.current):
            if om[i]<0:continue
            result[om[i]]['name']=o['name']
            for j,t in enumerate(o['tasks']):
                if tm[i][j]>=0:result[om[i]]['tasks'][tm[i][j]]=t['fields']['tag_name']
        return result

    def retired(self, previous):
        before=previous.names();after=self.names()
        result=[(i,j) for i,o in enumerate(before) for j,t in enumerate(o['tasks'])
                if t and (i>=len(after) or not after[i]['name'] or not after[i]['tasks'][j])]
        result.extend((i,0xffff) for i,o in enumerate(before) if o['name'] and not after[i]['name'])
        return result
