"""Undoable script-point layout with identities independent of names and indices."""
from dataclasses import asdict, replace
from functools import lru_cache
import json
from uuid import uuid4

import bpy

from ...tags import scenario_script_points as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import script_points as ui


def encode(catalog):
    return json.dumps([dict(id=sid, ids=list(ids), set=asdict(s),
                           poses=[asdict(catalog.points[f'{si}:{pi}'].pose) for pi in range(len(s.names))],
                           restrictions=[catalog.points[f'{si}:{pi}'].restriction for pi in range(len(s.names))],
                           references=[catalog.points[f'{si}:{pi}'].reference for pi in range(len(s.names))])
                       for si, (s, (sid, ids)) in enumerate(zip(catalog.sets, tags.identities(catalog)))])


@lru_cache(maxsize=8)
def decoded_layout(encoded):
    entries = json.loads(encoded)
    sets, ids, points = [], [], {}
    for si, entry in enumerate(entries):
        s = tags.PointSet(**dict(entry['set'], names=tuple(entry['set']['names'])))
        sets.append(s); ids.append((entry['id'], tuple(entry['ids'])))
        refs = entry.get('references', (-1,) * len(s.names))
        for pi, (name, pose, restriction, ref) in enumerate(zip(s.names, entry['poses'], entry['restrictions'], refs)):
            key = f'{si}:{pi}'
            points[key] = tags.Point(key, s.name, name, tags.Pose(tuple(pose['position']), tuple(pose['facing']), pose['bsp']),
                                     restriction, ref)
    return tuple(sets), tuple(ids), points


def decode(encoded, baseline):
    sets, ids, points = decoded_layout(encoded)
    return tags.with_identities(replace(baseline, sets=sets, points=points, identities=None), ids)


def edit(before, after):
    poses, references = {}, {}
    for key, p in after.points.items():
        old = before.points.get(tags.source_key(before, after, key))
        if old is None or old.pose != p.pose: poses[key] = p.pose
        if p.reference != (old.reference if old else -1):
            if not -1 <= p.reference < len(after.frames):
                raise ValueError('This new script point has an unresolved reference frame.')
            poses[key] = p.pose
            references[key] = p.reference, after.frames[p.reference] if p.reference >= 0 else None
    structural = before.sets != after.sets or tags.identities(before) != tags.identities(after)
    return tags.Edit(before.revision, poses, after.sets if structural else None,
                     tags.identities(after), tags.identities(before), references or None,
                     after.frames if before.frames != after.frames else None)


def collect(context, draft):
    before = ui.baseline(draft)
    desired = replace(decode(draft.layout, before), frames=ui.decode_frames(ui.working_frame_layout(draft)))
    children = [c for c in draft.collection.children if ui.SET in c]
    if sorted(c[ui.SET] for c in children) != list(range(len(desired.sets))):
        raise ValueError('Use Delete Set in the Script Points inspector, or undo the collection change.')
    seen, points = set(), dict(desired.points)
    for ob in ui.collection_objects(draft.collection):
        key = ob.get(ui.ROW)
        if key is None: continue
        if key not in points or key in seen or points[key].restriction:
            raise ValueError('Script point identities changed. Undo the object duplication or reload script points.')
        seen.add(key)
        point = points[key]
        old = before.points.get(tags.source_key(before, desired, key))
        points[key] = replace(point, pose=ui.sample(context, ob, old if old and old.reference == point.reference else point))
    if seen != {k for k,p in points.items() if not p.restriction}:
        raise ValueError('Use Delete Point in the Script Points inspector, or undo the object deletion.')
    result = edit(before, replace(desired, points=points))
    tags.validate(result, before)
    return result if result.changed or result.sets is not None or result.frame_layout is not None else None


def current(context, draft):
    return tags.desired(ui.collect(context,draft) or tags.Edit(draft.revision,{},base_identities=tags.identities(ui.baseline(draft))),ui.baseline(draft))


def commit(context, draft, before, after, selected=-1, preflight=True, frame_preview=None):
    # Stage against the latest saved tag before touching Blender's undoable state.
    if any(c.users != 1 or c.library or c.override_library for c in draft.collection.children if ui.SET in c):
        raise ValueError('Script point sets must be local collections belonging only to this scene.')
    baseline = ui._saved.get(draft.source) or ui.baseline(draft)
    proposal = edit(baseline, after)
    tags.validate(proposal, baseline)
    if preflight:
        with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.tags_root, game='reach', must_exist=True) as doc:
            from . import performances
            performance = performances.edit_for(context.scene, doc.system_path, doc.tags_root)
            staged = None
            if performance and performance.revision == performances.tags.revision(doc):
                staged = performances.tags.prepare(doc, performance)
            saved = tags.stage(doc, proposal)
            if staged is not None:
                performances.tags.finish(doc, staged, saved.catalog.identities)
    collections = {tags.identities(before)[c[ui.SET]][0]:c for c in draft.collection.children if ui.SET in c}
    objects = {tags.identities(before)[int(o[ui.ROW].split(':')[0])][1][int(o[ui.ROW].split(':')[1])]:o
               for o in ui.collection_objects(draft.collection) if ui.ROW in o}
    kept_collections, kept_objects = set(), set()
    if frame_preview is not None:
        reference, transform = frame_preview
        ui.frame_helper(draft, reference).matrix_world = ui.frame_matrix(context.scene, transform)
    for si,(item,(sid,pids)) in enumerate(zip(after.sets,tags.identities(after))):
        child = collections.get(sid)
        if child is None: child = ui.add_collection(draft,si,item.name)
        child[ui.SET] = si; child.name = item.name; kept_collections.add(child)
        for pi,pid in enumerate(pids):
            key = f'{si}:{pi}'; point = after.points[key]
            if point.restriction: continue
            ob = objects.get(pid)
            if ob is None: ob = ui.add_marker(context,child,point)
            elif before.points[ob[ui.ROW]].reference != point.reference:
                ui.place_marker(context, ob, point)
            ob[ui.ROW] = key; ob.name = point.name; kept_objects.add(ob)
    for ob in objects.values():
        if ob not in kept_objects: bpy.data.objects.remove(ob,do_unlink=True)
    for child in collections.values():
        if child not in kept_collections:
            # Do not erase unrelated user objects linked to an authored collection.
            for ob in tuple(child.objects):
                if ob.name not in draft.collection.objects: draft.collection.objects.link(ob)
                child.objects.unlink(ob)
            for nested in tuple(child.children):
                draft.collection.children.link(nested); child.children.unlink(nested)
            bpy.data.collections.remove(child)
    draft.layout = encode(after)
    draft.frame_layout = ui.encode_frames(after.frames) if after.frames != ui.baseline(draft).frames else ''
    # Retain the append-only metadata for older blends and tools.
    original_count = len(ui.decode_sets(draft.original_sets))
    draft.created = json.dumps([dict(set=asdict(s),poses=[asdict(after.points[f'{si}:{pi}'].pose) for pi in range(len(s.names))])
                                for si,s in enumerate(after.sets) if si>=original_count])
    context.view_layer.update()
    draft.active_set = str(selected) if 0<=selected<len(after.sets) else '-1'
    ui.workspaces._visibility.clear(); ui.changed(context=context)
    from . import performances
    performances.points_changed(context.scene)


def append(context, draft, item, poses, references=None):
    before = current(context,draft); si = len(before.sets)
    ids = (*tags.identities(before),(uuid4().hex,tuple(uuid4().hex for _ in poses)))
    points = dict(before.points)
    references = references if references is not None else [-1] * len(poses)
    points.update((f'{si}:{pi}', tags.Point(f'{si}:{pi}', item.name, name, pose, reference=reference))
                  for pi, (name, pose, reference) in enumerate(zip(item.names, poses, references)))
    after = replace(before,sets=(*before.sets,item),points=points,identities=ids)
    commit(context,draft,before,after,si)


class NWO_OT_EditScriptPoint(bpy.types.Operator):
    bl_idname = 'nwo.edit_script_point'
    bl_label = 'Edit Script Point'
    bl_description = 'Rename or delete a script point or set, preserving surviving script references'
    bl_options = {'REGISTER','UNDO'}
    action: bpy.props.EnumProperty(items=(('RENAME','Rename',''),('DELETE','Delete','')))
    whole_set: bpy.props.BoolProperty(default=False,options={'HIDDEN'})
    source: bpy.props.IntProperty(default=-1,options={'HIDDEN'})
    point: bpy.props.IntProperty(default=-1,options={'HIDDEN'})
    name: bpy.props.StringProperty(name='Name',maxlen=31)

    @classmethod
    def poll(cls,context): return ui.NWO_OT_CreateScriptPointSet.poll(context) and bool(ui.draft_for(context.scene).layout)

    def target(self,context):
        si = self.source if self.source>=0 else ui.selection(context)
        pi = self.point
        if pi<0 and context.object and ui.ROW in context.object: pi=int(context.object[ui.ROW].split(':')[1])
        return si,pi

    def invoke(self,context,event):
        draft=ui.draft_for(context.scene); si,pi=self.target(context); sets=ui.definitions(draft)
        if not 0<=si<len(sets) or (not self.whole_set and not 0<=pi<len(sets[si].names)): return {'CANCELLED'}
        self.source,self.point=si,pi
        self.name=sets[si].name if self.whole_set else sets[si].names[pi]
        if self.action=='DELETE':
            return context.window_manager.invoke_confirm(self,event,title='Delete Point Set?' if self.whole_set else 'Delete Script Point?',
                message='Referenced targets cannot be deleted. Surviving script references will be preserved.',confirm_text='Delete')
        return context.window_manager.invoke_props_dialog(self,title='Rename Point Set' if self.whole_set else 'Rename Script Point')

    def draw(self,context):
        self.layout.prop(self,'name')
        self.layout.label(text='Save Scenario Tag updates script references.', icon='INFO')
        self.layout.label(text='Script compilation stays separate.')

    def execute(self,context):
        draft=ui.draft_for(context.scene)
        try:
            before=current(context,draft); si,pi=self.target(context)
            entries=json.loads(encode(before))
            if not 0<=si<len(entries): raise ValueError('Select a point set.')
            item=entries[si]
            if not self.whole_set and not 0<=pi<len(item['ids']): raise ValueError('Select a script point.')
            if self.action=='RENAME':
                tags.valid_name(self.name)
                if self.whole_set: item['set']['name']=self.name
                else: item['set']['names'][pi]=self.name
            elif self.whole_set: entries.pop(si)
            else:
                for field in ('ids','poses','restrictions','references'): item[field].pop(pi)
                item['set']['names'].pop(pi)
            after=decode(json.dumps(entries),before)
            commit(context,draft,before,after,min(si,len(entries)-1))
        except (OSError,ValueError,RuntimeError) as exc:
            self.report({'ERROR'},str(exc)); return {'CANCELLED'}
        return {'FINISHED'}
