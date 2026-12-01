"""AI cue markers, task assignments and undoable Blender-owned drafts."""
from dataclasses import replace
from functools import lru_cache
from math import remainder, tau
from uuid import uuid4
import json

import bpy
from bpy.app.handlers import persistent
from mathutils import Euler, Vector

from ...coordinate_system import CoordinateSystem
from ... import import_transform
from ...game.sapien_edit_status import Phase
from ...tags import scenario_cues as tags
from . import workspaces, navigation_edit

ROW='foundry_ai_cue'
COLLECTION='foundry_ai_cues'
_saved={}
_loading=False

def draft_for(scene):return getattr(scene,'nwo_cue_draft',None)
@lru_cache(maxsize=8)
def decode(text):return tags.decode(text)
def key(scene,d):return scene.session_uid,d.source
def changed(self=None,context=None):
    if not _loading:
        from ..game_view_sapien_cues import changed as notify
        notify(self,context)

def renamed(self,context):
    ob=self.id_data
    if isinstance(ob,bpy.types.Object) and ROW in ob and self.cue_name:ob.name=self.cue_name
    changed(self,context)

def available(context,base):
    from . import objective_draft
    draft=getattr(context.scene,'nwo_objective_draft',None)
    d=draft_for(context.scene)
    if draft and draft.baseline and d and (draft.source,draft.tags_root)==(d.source,d.tags_root):
        data=objective_draft.snapshot(context.scene)
        return replace(base,tasks=tuple((o['name'],t['fields']['tag_name']) for o in data if not o.get('deleted') for t in o['tasks'] if not t.get('deleted')))
    return base

def selected(context,d=None):
    d=d or draft_for(context.scene);ob=context.object
    return ob if d and d.collection and ob and ob.name in d.collection.all_objects and ROW in ob else None

def snapshot(context,d):
    base=decode(d.baseline);cs=CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale,cs.forward)!=(d.scale,d.forward):raise ValueError('Restore the scene units and forward axis used to load AI cues.')
    if context.scene.library or context.scene.override_library or not d.collection or d.collection.users!=2:raise ValueError('Use a local scene with its own AI cue collection.')
    axes=import_transform.rotation_matrix(context.scene.nwo).to_3x3();rows=[]
    old={c.uid:c for c in base.rows}
    for ob in d.collection.all_objects:
        if ROW not in ob:continue
        if ob.type!='EMPTY' or ob.library or ob.override_library or ob.parent or ob.constraints or ob.animation_data or len(ob.users_collection)!=1:raise ValueError('Use local, unparented cue empties without animation or constraints.')
        basis=ob.matrix_world.to_3x3()
        if basis.determinant()<=0 or any(abs(c.length-1)>1e-4 for c in basis.col) or any(abs(basis.col[i].dot(basis.col[j]))>1e-4 for i,j in ((0,1),(0,2),(1,2))):raise ValueError('AI cues require unit scale without shear.')
        p=ob.nwo_cue;prior=old.get(ob[ROW]);rotation=axes.transposed()@basis@axes
        angles=rotation.to_euler('ZYX');facing=(angles.z,-angles.y);roll=angles.x
        position=tuple((axes.transposed()@ob.matrix_world.translation)*cs.to_world_scale)
        if prior:
            if navigation_edit.same_position(position,prior.position):position=prior.position
            if all(abs(remainder(a-b,tau))<1e-5 for a,b in zip((*facing,roll),(*prior.facing,prior.roll))):facing,roll=prior.facing,prior.roll
        rows.append(tags.Cue(ob[ROW],p.kind,p.cue_name,position,facing,roll,p.frame,p.bsp,p.folder,p.flag,tuple((a.objective,a.task) for a in p.tasks),p.settings))
    order={r.uid:i for i,r in enumerate(base.rows)}
    return replace(available(context,base),rows=tuple(sorted(rows,key=lambda r:(tuple(tags.BLOCKS).index(r.kind),order.get(r.uid,65536),r.uid))))

def live_edit(context,d):
    context.view_layer.update();before=_saved.get(key(context.scene,d),decode(d.baseline));after=snapshot(context,d)
    edit=tags.Edit(before,after);tags.validate(edit,before,available=after);return edit

def edit_for(context,path,root):
    d=draft_for(context.scene)
    if not d or not d.baseline or (d.source,d.tags_root)!=(str(path),str(root)):return None
    e=live_edit(context,d);return e if tags.values(e.before)!=tags.values(e.after) else None

def accept_saved(scene,result):
    if result is None:return lambda:None
    d=draft_for(scene);previous=d.baseline;cached=_saved.get(key(scene,d));old_links={};old_settings={}
    for ob in d.collection.all_objects:
        c=next((c for c in result.catalog.rows if c.uid==ob.get(ROW)),None)
        if c:
            old_links[ob.name]=tuple((a.objective,a.task) for a in ob.nwo_cue.tasks)
            old_settings[ob.name]=ob.nwo_cue.settings
            assign(ob.nwo_cue,c.tasks)
            ob.nwo_cue.settings=c.settings
    d.baseline=tags.encode(result.catalog);_saved[key(scene,d)]=result.catalog
    def rollback():
        d.baseline=previous
        for name,links in old_links.items():
            if (ob:=bpy.data.objects.get(name)):assign(ob.nwo_cue,links);ob.nwo_cue.settings=old_settings[name]
        if cached is None:_saved.pop(key(scene,d),None)
        else:_saved[key(scene,d)]=cached
    return rollback

def assign(p,links):
    p.tasks.clear()
    for objective,task in links:a=p.tasks.add();a.objective,a.task=objective,task

def make(context,d,c):
    ob=bpy.data.objects.new(c.name,None);d.collection.objects.link(ob);ob[ROW]=c.uid
    ob.hide_render=True;ob.nwo.export_this=False;ob.lock_scale=(True,True,True);ob.rotation_mode='ZYX'
    ob.empty_display_type='ARROWS';ob.empty_display_size=CoordinateSystem.from_scene(context.scene.nwo).distance(.35,world_units=True)
    axes=import_transform.rotation_matrix(context.scene.nwo).to_3x3();rot=Euler((c.roll,-c.facing[1],c.facing[0]),'ZYX').to_matrix()
    matrix=(axes@rot@axes.transposed()).to_4x4();matrix.translation=(axes@Vector(c.position))/CoordinateSystem.from_scene(context.scene.nwo).to_world_scale;ob.matrix_world=matrix
    p=ob.nwo_cue
    for k in ('kind','frame','bsp','folder','flag','settings'):setattr(p,k,getattr(c,k))
    p.cue_name=c.name;assign(p,c.tasks)
    return ob

def clear(d):
    parent=d.collection;d.collection=None
    if parent:
        for ob in tuple(parent.all_objects):
            if ROW in ob and len(ob.users_collection)==1 and not ob.library:bpy.data.objects.remove(ob,do_unlink=True)
        if not parent.all_objects and not parent.children and parent.users==1:bpy.data.collections.remove(parent)
    d.baseline=d.source=d.tags_root=''

def protects(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or not reload and (d.source,d.tags_root)==(str(path),str(root)):return False
    try:return bool(edit_for(context,d.source,d.tags_root))
    except (ValueError,RuntimeError):return True

def reset(context,path,root,reload=False):
    d=draft_for(context.scene)
    if d and d.baseline and (reload or (d.source,d.tags_root)!=(str(path),str(root))):clear(d)

def load(context,path,root):
    global _loading
    d=draft_for(context.scene)
    if d.baseline and (d.source,d.tags_root)==(str(path),str(root)):return
    cat=tags.read(path,root);_loading=True
    try:
        clear(d);d.source,d.tags_root=str(path),str(root);cs=CoordinateSystem.from_scene(context.scene.nwo);d.scale,d.forward=cs.scale,cs.forward
        d.baseline=tags.encode(cat);_saved.pop(key(context.scene,d),None)
        d.collection=bpy.data.collections.new('AI Cues');d.collection[COLLECTION]=True;context.scene.collection.children.link(d.collection)
        for c in cat.rows:make(context,d,c)
    finally:_loading=False
    workspaces._visibility.clear();changed(context=context)

class NWO_CueTask(bpy.types.PropertyGroup):
    objective:bpy.props.StringProperty(update=changed)
    task:bpy.props.StringProperty(update=changed)

class NWO_Cue(bpy.types.PropertyGroup):
    cue_name:bpy.props.StringProperty(name='Name',update=renamed)
    kind:bpy.props.StringProperty()
    frame:bpy.props.IntProperty(default=-1)
    bsp:bpy.props.IntProperty(name='BSP',default=-1,min=-1,update=changed)
    folder:bpy.props.IntProperty(default=-1)
    flag:bpy.props.BoolProperty(update=changed)
    tasks:bpy.props.CollectionProperty(type=NWO_CueTask)
    settings:bpy.props.StringProperty(default='{}',update=changed)

class NWO_CueDraft(bpy.types.PropertyGroup):
    source:bpy.props.StringProperty()
    tags_root:bpy.props.StringProperty()
    baseline:bpy.props.StringProperty()
    scale:bpy.props.StringProperty()
    forward:bpy.props.StringProperty()
    collection:bpy.props.PointerProperty(type=bpy.types.Collection)

class NWO_OT_CueEdit(bpy.types.Operator):
    bl_idname='nwo.cue_edit';bl_label='Edit AI Cue';bl_options={'UNDO','REGISTER'}
    action:bpy.props.StringProperty(default='ADD')
    kind:bpy.props.EnumProperty(items=(('QUICK','Template Cue','Use an AI globals template'),('FULL','Full Cue','Set the cue payload directly')))
    index:bpy.props.IntProperty()
    def execute(self,context):
        d=draft_for(context.scene);ob=selected(context,d)
        try:
            if not d or not d.collection:raise ValueError('Load Halo AI Placements first.')
            if self.action=='DELETE':
                if not ob:raise ValueError('Select an AI cue.')
                bpy.data.objects.remove(ob,do_unlink=True);changed(context=context);return {'FINISHED'}
            if self.action=='UNASSIGN':
                if not ob:raise ValueError('Select an AI cue.')
                ob.nwo_cue.tasks.remove(self.index);changed(context=context);return {'FINISHED'}
            e=live_edit(context,d)
            if self.action in {'ADD','DUPLICATE'}:
                if len(e.after.rows)>=256:raise ValueError('Reach supports at most 256 cues.')
                previous=next((c for c in e.after.rows if c.uid==ob.get(ROW)),None) if ob else None
                if self.action=='DUPLICATE' and previous is None:raise ValueError('Select a cue to duplicate.')
                base=(previous.name+'_copy') if self.action=='DUPLICATE' else 'cue';names={c.name.casefold() for c in e.after.rows};name=base;i=1
                while name.casefold() in names:name=f'{base}_{i}';i+=1
                c=replace(previous,uid=uuid4().hex,name=name) if self.action=='DUPLICATE' else tags.Cue(uuid4().hex,self.kind,name,settings=tags.default_settings(self.kind))
                if self.action=='ADD' and self.kind=='QUICK':
                    if not e.after.templates:raise ValueError('This project has no cue templates in its AI globals.')
                    settings=json.loads(c.settings)
                    if settings['template'] not in e.after.templates:settings['template']=e.after.templates[0]
                    c=replace(c,settings=tags.packed(settings))
                ob=make(context,d,c)
                if self.action=='ADD':ob.location=context.scene.cursor.location
                for o in context.selected_objects:o.select_set(False)
                ob.select_set(True);context.view_layer.objects.active=ob
            elif not ob:raise ValueError('Select an AI cue.')
            elif self.action=='TASK':
                pair=e.after.tasks[self.index];links=[(a.objective,a.task) for a in ob.nwo_cue.tasks]
                if pair in links:links.remove(pair)
                else:
                    if len(links)>=16:raise ValueError('A cue supports at most 16 task assignments.')
                    links.append(pair)
                assign(ob.nwo_cue,links)
            changed(context=context);return {'FINISHED'}
        except (ValueError,IndexError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}

@lru_cache(maxsize=16)
def choices(names):return [(str(i),name,'') for i,name in enumerate(names)]
def assignment_items(self,context):
    d=draft_for(context.scene)
    if not d or not d.baseline:return []
    cat=available(context,decode(d.baseline))
    names=tuple(' / '.join(p) for p in cat.tasks) if self.target=='TASK' else ('Any',*(cat.characters if self.target=='CHARACTER' else cat.weapons))
    return choices(names)

class NWO_OT_CueAssignment(bpy.types.Operator):
    bl_idname='nwo.cue_assignment';bl_label='Assign Cue';bl_options={'UNDO'};bl_property='choice'
    target:bpy.props.StringProperty(default='TASK')
    choice:bpy.props.EnumProperty(items=assignment_items)
    def invoke(self,context,event):context.window_manager.invoke_search_popup(self);return {'RUNNING_MODAL'}
    def execute(self,context):
        ob=selected(context);d=draft_for(context.scene)
        if not ob:return {'CANCELLED'}
        if self.target=='TASK':return bpy.ops.nwo.cue_edit(action='TASK',index=int(self.choice))
        cat=decode(d.baseline);names=cat.characters if self.target=='CHARACTER' else cat.weapons
        field=self.target.lower();index=int(self.choice)-1;name=names[index] if 0<=index<len(names) else ''
        data=json.loads(ob.nwo_cue.settings)
        if ob.nwo_cue.kind=='QUICK':data[field]=name
        else:
            entries=data['distribution'][field+'s']
            if not name:entries.clear()
            elif any(r[field]==name for r in entries):entries[:]=[r for r in entries if r[field]!=name]
            elif len(entries)<8:entries.append({field:name,**({'flags':[]} if field=='character' else {})})
            else:self.report({'ERROR'},'A cue supports at most eight filters of each type.');return {'CANCELLED'}
        ob.nwo_cue.settings=tags.packed(data);return {'FINISHED'}

def template_items(self,context):
    d=draft_for(context.scene);return [(s,s,'') for s in decode(d.baseline).templates] if d and d.baseline else []

class NWO_OT_CueSettings(bpy.types.Operator):
    bl_idname='nwo.cue_settings';bl_label='Cue Behaviour';bl_options={'UNDO','REGISTER'}
    template:bpy.props.EnumProperty(name='Template',items=template_items)
    payload:bpy.props.EnumProperty(name='Behaviour',items=[(s,s.title(),'') for s in tags.PAYLOADS])
    text:bpy.props.StringProperty(name='Stimulus / Script / Sync Group')
    radius:bpy.props.FloatProperty(name='Firing Point Radius',default=2,min=.01)
    cooldown:bpy.props.FloatProperty(name='Cooldown',min=0)
    preference:bpy.props.EnumProperty(name='Preference',items=[(s,s.title(),'') for s in ('low','high','total')])
    limit_radius:bpy.props.BoolProperty(name='Limit Distribution Radius')
    distribution_radius:bpy.props.FloatProperty(name='Distribution Radius',default=10,min=0)
    travel:bpy.props.IntProperty(name='Travel Time (Ticks)',min=0,max=32767)
    limit_chance:bpy.props.BoolProperty(name='Limit Probability')
    chance:bpy.props.FloatProperty(name='Chance per Second',min=0,max=1,default=1)
    def invoke(self,context,event):
        ob=selected(context)
        if not ob:return {'CANCELLED'}
        data=json.loads(ob.nwo_cue.settings)
        if ob.nwo_cue.kind=='QUICK':
            if data['template'] in decode(draft_for(context.scene).baseline).templates:self.template=data['template']
        else:
            self.payload=next((k for k,v in data['payload'].items() if v),'stimulus');r=next(iter(data['payload'][self.payload]),{})
            self.text=r.get('stimulus type',r.get('script function name',r.get('sync action group name','')));self.radius=r.get('radius',2);self.cooldown=r.get('cooldown',0);self.preference=r.get('preference','low')
            dist=data['distribution'];self.limit_radius=bool(dist['radius']);self.limit_chance=bool(dist['probability'])
            if self.limit_radius:self.distribution_radius=dist['radius'][0]['radius'];self.travel=dist['radius'][0]['travel time (ticks)']
            if self.limit_chance:self.chance=dist['probability'][0]['chance per second']
        return context.window_manager.invoke_props_dialog(self,width=430)
    def draw(self,context):
        l=self.layout;ob=selected(context)
        if not ob:return
        if ob.nwo_cue.kind=='QUICK':l.prop(self,'template');return
        l.prop(self,'payload')
        if self.payload=='firing points':l.prop(self,'radius')
        elif self.payload=='combat cue':l.prop(self,'preference')
        else:l.prop(self,'text')
        if self.payload=='combat sync action':l.prop(self,'cooldown')
        l.prop(self,'limit_radius')
        if self.limit_radius:l.prop(self,'distribution_radius');l.prop(self,'travel')
        l.prop(self,'limit_chance')
        if self.limit_chance:l.prop(self,'chance')
    def execute(self,context):
        ob=selected(context)
        if not ob:return {'CANCELLED'}
        try:
            data=json.loads(ob.nwo_cue.settings)
            if ob.nwo_cue.kind=='QUICK':data['template']=self.template
            else:
                old=data['payload'].get(self.payload);data['payload']=json.loads(tags.default_settings('FULL',self.payload))['payload']
                if old:data['payload'][self.payload]=old
                r=data['payload'][self.payload][0]
                if self.payload=='firing points':r['radius']=self.radius
                elif self.payload=='combat cue':r['preference']=self.preference
                else:
                    if not self.text.strip():raise ValueError('Enter the stimulus, script function or sync group name.')
                    r[{'stimulus':'stimulus type','script':'script function name','combat sync action':'sync action group name'}[self.payload]]=self.text.strip()
                if self.payload=='combat sync action':r['cooldown']=self.cooldown
                data['distribution']['radius']=[{'radius':self.distribution_radius,'travel time (ticks)':self.travel}] if self.limit_radius else []
                data['distribution']['probability']=[{'chance per second':self.chance}] if self.limit_chance else []
            ob.nwo_cue.settings=tags.packed(data);changed(context=context);return {'FINISHED'}
        except ValueError as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}

def inspector(layout,context):
    ob=selected(context)
    if not ob:layout.label(text='Select an AI cue in the Outliner.');return
    p=ob.nwo_cue;layout.prop(p,'cue_name');layout.label(text='Template Cue' if p.kind=='QUICK' else 'Full Cue')
    if p.frame!=-1:
        layout.label(text='Attached cue: read-only.',icon='INFO')
        from . import cue_preview
        cue_preview.draw(layout,context)
        return
    layout.prop(p,'flag',text="Do Not Distribute to Children" if p.kind=='QUICK' else 'Not Initially Placed')
    data=json.loads(p.settings);layout.label(text=data['template'] if p.kind=='QUICK' else ', '.join(k.title() for k,v in data['payload'].items() if v))
    layout.operator('nwo.cue_settings',text='Edit Behaviour…')
    row=layout.row(align=True)
    for target in ('CHARACTER','WEAPON'):row.operator('nwo.cue_assignment',text=target.title()+' Filter…').target=target
    filters={k:([data[k]] if data[k] else []) for k in ('character','weapon')} if p.kind=='QUICK' else {k:[r[k] for r in data['distribution'][k+'s']] for k in ('character','weapon')}
    for field,names in filters.items():
        for name in names:layout.label(text=f'{field.title()}: {name.rsplit("/",1)[-1]}')
    layout.operator('nwo.cue_assignment',text='Assign Objective Task…',icon='VIEWZOOM').target='TASK'
    for i,a in enumerate(p.tasks):
        row=layout.row(align=True);row.label(text=f'{a.objective} / {a.task}');op=row.operator('nwo.cue_edit',text='',icon='X');op.action='UNASSIGN';op.index=i
    row=layout.row(align=True)
    for action in ('DUPLICATE','DELETE'):row.operator('nwo.cue_edit',text=action.title()).action=action
    from . import cue_preview
    cue_preview.draw(layout,context)

class NWO_OT_RetryCueSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_cue_sync'
    bl_label = 'Retry Cue Sync'
    bl_description = 'Apply the current Blender cue draft to Sapien again'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.authoring_busy:
            return False
        result = controller.readiness.features.get('cues')
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT})

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).cues.restore()
        return {'FINISHED'}


def draw_actions(layout,context):
    d=draft_for(context.scene)
    if not d or not d.baseline:return
    box=layout.box();box.label(text='AI Cues');row=box.row(align=True)
    for kind,label in (('QUICK','Template Cue'),('FULL','Full Cue')):row.operator('nwo.cue_edit',text=label,icon='ADD').kind=kind
    if NWO_OT_RetryCueSync.poll(context):
        box.operator('nwo.retry_cue_sync', icon='FILE_REFRESH')

class NWO_PT_Cues(bpy.types.Panel):
    bl_label='AI Cue';bl_idname='NWO_PT_ai_cues';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category=workspaces.INSPECTOR_TAB
    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='PLACEMENTS' and selected(context) is not None
    def draw(self,context):
        d=draft_for(context.scene);l=self.layout
        if not d or not d.baseline:l.label(text='Load an AI Placements scenario.');return
        inspector(l,context)

class NWO_PT_CueProperties(bpy.types.Panel):
    bl_label='AI Cue';bl_idname='NWO_PT_cue_properties';bl_space_type='PROPERTIES';bl_region_type='WINDOW';bl_context='object'
    @classmethod
    def poll(cls,context):return selected(context) is not None
    def draw(self,context):inspector(self.layout,context)

@persistent
def after_load(_):_saved.clear();decode.cache_clear();choices.cache_clear()
classes=(NWO_CueTask,NWO_Cue,NWO_CueDraft,NWO_OT_CueEdit,NWO_OT_CueAssignment,NWO_OT_CueSettings,
         NWO_OT_RetryCueSync,NWO_PT_Cues,NWO_PT_CueProperties)
def register():
    for c in classes:bpy.utils.register_class(c)
    bpy.types.Scene.nwo_cue_draft=bpy.props.PointerProperty(type=NWO_CueDraft)
    bpy.types.Object.nwo_cue=bpy.props.PointerProperty(type=NWO_Cue)
    bpy.app.handlers.load_post.append(after_load)
    from . import cue_preview
    cue_preview.register()
def unregister():
    from . import cue_preview
    cue_preview.unregister()
    bpy.app.handlers.load_post.remove(after_load);after_load(None)
    del bpy.types.Scene.nwo_cue_draft;del bpy.types.Object.nwo_cue
    for c in reversed(classes):bpy.utils.unregister_class(c)
