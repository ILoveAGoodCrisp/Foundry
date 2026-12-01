"""Compact canonical decorator identities across save, reimport and history.

Paged integer maps retain deleted point identities without allocating a Python
dictionary entry per point. Plans copy only changed mapping pages and become
authoritative only after the engine acknowledges the corresponding edit.
"""
from copy import copy
from dataclasses import dataclass,field,replace
from hashlib import sha256
import struct
from uuid import uuid4

from .sapien_objective_tree import PendingEdit
from ..tags import scenario_decorator_edits as tags


class Points:
    PAGE=1024
    def __init__(self,pages=None):self.pages=pages or {};self.changed={}
    def fork(self):return Points(self.pages)
    def get(self,key):
        page=self.changed.get(key//self.PAGE,self.pages.get(key//self.PAGE))
        return struct.unpack_from('<I',page,(key%self.PAGE)*4)[0] if page is not None else 0
    def put(self,key,value):
        page=key//self.PAGE
        if page not in self.changed:self.changed[page]=bytearray(self.pages.get(page,bytes(self.PAGE*4)))
        struct.pack_into('<I',self.changed[page],(key%self.PAGE)*4,value)
    def freeze(self):
        if self.changed:
            self.pages={**self.pages,**{k:bytes(v) for k,v in self.changed.items()}};self.changed={}
        return self


def key(cat):
    data=(cat.revision,tuple(p.uid for p in cat.palette),tuple((s.uid,sha256(s.ids).hexdigest()) for s in cat.sets))
    return sha256(repr(data).encode()).hexdigest()


def semantic(cat):
    if not cat.present:return cat.bsps,False
    group=bytearray(cat.group);group[36:44]=bytes(8);group[72:80]=bytes(8)
    return (cat.bsps,True,tuple((s.path,len(s.rows),s.signature) for s in cat.sets),
        tuple((p.name,tuple(tags.ordinal(cat.sets,s) for s in p.sets),p.weights) for p in cat.palette),bytes(group),
        tags.ordinal(cat.sets,cat.current_set),tags.ordinal(cat.palette,cat.current_palette))


def fingerprint(cat):
    digest=sha256(repr(semantic(cat)).encode())
    for p in cat.palette:digest.update(p.uid.encode()+b'\0')
    for s in cat.sets:digest.update(s.uid.encode()+b'\0');digest.update(s.ids)
    return digest.digest()


@dataclass
class Space:
    fingerprint: bytes
    sets: dict=field(default_factory=dict)
    palette: dict=field(default_factory=dict)
    points: dict=field(default_factory=dict)
    cached: dict=field(default_factory=dict)

    def fork(self):return Space(self.fingerprint,dict(self.sets),dict(self.palette),dict(self.points),dict(self.cached))


class Identities:
    def __init__(self,cat):
        tags.validate(tags.Edit(cat,cat),cat)
        self.spaces={};self.next_ids={};self.current=cat
        space=Space(fingerprint(cat))
        for p in cat.palette:space.palette[p.uid]=uuid4().hex
        for s in cat.sets:
            uid=space.sets[s.uid]=uuid4().hex;mapping=Points()
            canonical=tags.ids(len(s.rows)//80)
            for external,point in zip(s.key_list,tags.keys(canonical)):mapping.put(external,point)
            space.points[s.uid]=mapping.freeze();space.cached[s.uid]=(s.ids,canonical)
            self.next_ids[uid]=len(s.rows)//80+1
        self.model=self.resolve(cat,space,create=False)
        self.active=key(cat);self.spaces[self.active]=space

    def resolve(self,cat,space,*,create):
        def identity(table,external):
            if external not in table:
                if not create:raise PendingEdit('An unmapped decorator identity changed outside Blender.')
                table[external]=uuid4().hex
            return table[external]
        sets=[]
        for source in cat.sets:
            uid=identity(space.sets,source.uid)
            cached=space.cached.get(source.uid)
            if cached and source.ids==cached[0]:point_ids=cached[1]
            else:
                mapping=space.points.get(source.uid,Points()).fork();point_ids=bytearray(len(source.ids))
                next_id=self.next_ids.get(uid,1)
                for i,external in enumerate(source.key_list):
                    point=mapping.get(external)
                    if not point:
                        if not create:raise PendingEdit('An unmapped decorator point changed outside Blender.')
                        if next_id>=0x80000000:raise PendingEdit('Decorator point identity capacity reached; save and reopen Set Dressing.')
                        point=next_id;next_id+=1;mapping.put(external,point)
                    struct.pack_into('<I',point_ids,i*4,point)
                point_ids=bytes(point_ids);space.points[source.uid]=mapping.freeze()
                space.cached[source.uid]=(source.ids,point_ids);self.next_ids[uid]=next_id
            sets.append(replace(source,uid=uid,ids=point_ids))
        palette=[]
        for source in cat.palette:
            uid=identity(space.palette,source.uid)
            palette.append(replace(source,uid=uid,sets=tuple(space.sets.get(s,s) for s in source.sets)))
        result=replace(cat,sets=tuple(sets),palette=tuple(palette),current_set=space.sets.get(cat.current_set,cat.current_set),current_palette=space.palette.get(cat.current_palette,cat.current_palette))
        old={s.uid:s for s in getattr(self,'model',result).sets}
        return replace(result,sets=tuple(old[s.uid] if old.get(s.uid)==s else s for s in result.sets))

    def plan(self,before,after):
        planned=copy(self);planned.spaces=dict(self.spaces);planned.next_ids=dict(self.next_ids)
        namespace=key(before);space=self.spaces.get(namespace)
        if space is None:
            if semantic(before)!=semantic(self.current):raise PendingEdit('This decorator baseline is not acknowledged. Reload Set Dressing and Live View.')
            same=(tuple(p.uid for p in before.palette)==tuple(p.uid for p in self.current.palette)
                  and tuple((v.uid,v.ids) for v in before.sets)==tuple((v.uid,v.ids) for v in self.current.sets))
            if same:
                # Save preserves Blender IDs. Keep deleted-row tombstones too:
                # Undo may restore a point using the newly saved baseline.
                space=self.spaces[self.active].fork();space.fingerprint=fingerprint(before)
            else:
                # A fresh tag import uses ordinal IDs, which can mean different
                # points after compaction. Bind those IDs by acknowledged order.
                space=Space(fingerprint(before))
                for source,model in zip(before.palette,self.model.palette):space.palette[source.uid]=model.uid
                for source,model in zip(before.sets,self.model.sets):
                    space.sets[source.uid]=model.uid;mapping=Points()
                    for external,point in zip(source.key_list,model.key_list):mapping.put(external,point)
                    space.points[source.uid]=mapping.freeze();space.cached[source.uid]=(source.ids,model.ids)
        elif space.fingerprint!=fingerprint(before):
            raise PendingEdit('The decorator baseline changed outside Blender.')
        try:tags.validate(tags.Edit(before,after),before)
        except ValueError as exc:raise PendingEdit(str(exc)) from exc
        space=space.fork()
        effective_before=planned.resolve(before,space,create=False)
        effective_after=planned.resolve(after,space,create=True)
        planned.spaces[namespace]=space;planned.active=namespace;planned.current=after;planned.model=effective_after
        return planned,tags.Edit(effective_before,effective_after)
