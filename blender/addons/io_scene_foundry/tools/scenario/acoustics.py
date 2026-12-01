"""Blender-authoritative acoustic outlines and transition planes."""
from copy import deepcopy
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_acoustics as tags
from . import environment, environment_volumes as volumes, workspaces

_curves=set()
_counts={}
_sampling=False
_enum_items=()
_list_key=None
_building_list=False
LABELS={tags.SECTORS:'Acoustic Sector',tags.TRANSITIONS:'Acoustic Transition'}
changed=volumes.changed
select=volumes.select


class NWO_AcousticObject(bpy.types.PropertyGroup):
    source:bpy.props.StringProperty()
    identity:bpy.props.StringProperty()
    order:bpy.props.IntProperty()
    kind:bpy.props.StringProperty()
    preset:bpy.props.StringProperty(update=changed)
    height:bpy.props.FloatProperty(name='Height Above Points',min=0,subtype='DISTANCE',update=changed)
    sink:bpy.props.FloatProperty(name='Depth Below Points',min=0,subtype='DISTANCE',update=changed)
    width:bpy.props.FloatProperty(name='Width',min=.0001,default=1,subtype='DISTANCE',update=changed)
    transition_height:bpy.props.FloatProperty(name='Height',min=.0001,default=1,subtype='DISTANCE',update=changed)
    offset_0:bpy.props.FloatProperty(name='Front Sample Distance',min=0,subtype='DISTANCE',update=changed)
    offset_1:bpy.props.FloatProperty(name='Back Sample Distance',min=0,subtype='DISTANCE',update=changed)


def list_selected(state,context):
    if not _building_list and 0<=state.active<len(state.items):
        ob=state.items[state.active].object
        if ob and ob.name in context.view_layer.objects:select(context,ob)


class NWO_AcousticListItem(bpy.types.PropertyGroup):
    object:bpy.props.PointerProperty(type=bpy.types.Object)


class NWO_AcousticBrowser(bpy.types.PropertyGroup):
    kind:bpy.props.EnumProperty(name='Objects',items=((tags.SECTORS,'Sectors','First containing sector wins'),(tags.TRANSITIONS,'Transitions','Blend between two acoustic samples')))
    items:bpy.props.CollectionProperty(type=NWO_AcousticListItem)
    active:bpy.props.IntProperty(default=-1,update=list_selected)


class NWO_UL_AcousticObjects(bpy.types.UIList):
    def draw_item(self,context,layout,data,item,icon,active_data,active_propname,index):
        ob=item.object
        if ob:layout.label(text=ob.name,icon='CURVE_DATA' if ob.type=='CURVE' else 'EMPTY_ARROWS')
    def filter_items(self,context,data,propname):
        query=self.filter_name.casefold()
        return [self.bitflag_filter_item if row.object and query in row.object.name.casefold() else 0 for row in data.items],[]


def refresh_list(context):
    global _list_key,_building_list
    draft=context.scene.nwo_cluster_draft;state=context.window_manager.nwo_acoustic_browser
    key=context.scene.as_pointer(),draft.token,state.kind
    _building_list=True
    try:
        if key!=_list_key:
            state.items.clear()
            for ob in sorted(objects(draft),key=lambda o:(o.nwo_acoustic.order,o.nwo_acoustic.identity)):
                if ob.nwo_acoustic.kind==state.kind:state.items.add().object=ob
            _list_key=key
        active=next((i for i,row in enumerate(state.items) if row.object==context.object),-1)
        if state.active!=active:state.active=active
    finally:_building_list=False
    return state


def objects(draft):
    return [ob for ob in draft.id_data.objects if ob.nwo_acoustic.source==draft.source]


def collection(draft,block):
    # The same environment root keeps acoustic and atmosphere tools together.
    return volumes.collection(draft,block,label=LABELS[block]+'s')


def create(draft,block,row,preset=''):
    cs=CoordinateSystem.from_scene(draft.id_data.nwo)
    if block==tags.SECTORS:
        points=[cs.position(p,world_units=True) for p in row['points']]
        center=sum(points,Vector())/len(points)
        data=bpy.data.curves.new(LABELS[block],'CURVE');data.dimensions='3D'
        spline=data.splines.new('POLY');spline.use_cyclic_u=True;spline.points.add(len(points)-1)
        for point,position in zip(spline.points,points):point.co=(*(position-center),1)
        _curves.add(data.session_uid)
    else:
        data=None;center=cs.position(row['center'],world_units=True)
    order=max((o.nwo_acoustic.order for o in objects(draft) if o.nwo_acoustic.kind==block),default=-1)+1
    ob=bpy.data.objects.new(LABELS[block],data);collection(draft,block).objects.link(ob)
    ob.location=center;ob.hide_render=True;ob.nwo.export_this=False
    p=ob.nwo_acoustic;p.source=draft.source;p.identity=row['key'];p.kind=block;p.preset=preset;p.order=order
    if block==tags.SECTORS:
        ob.lock_rotation=(True,True,False);ob.display_type='WIRE'
        p.height=cs.distance(row['height'],world_units=True);p.sink=cs.distance(row['sink'],world_units=True)
    else:
        rot=axis_rotation(cs.to_halo_rotation).to_3x3().inverted()
        f,u=((rot@Vector(row[n])).normalized() for n in ('forward','up'))
        ob.rotation_mode='QUATERNION';ob.rotation_quaternion=Matrix((f,u.cross(f),u)).transposed().to_quaternion()
        ob.empty_display_type='ARROWS';ob.empty_display_size=cs.distance(.25,world_units=True)
        p.width=cs.distance(row['half width']*2,world_units=True)
        p.transition_height=cs.distance(row['half height']*2,world_units=True)
        p.offset_0=cs.distance(row['sample point offset 0'],world_units=True)
        p.offset_1=cs.distance(row['sample point offset 1'],world_units=True)
    return ob


def load(context,*,reset=False):
    draft=context.scene.nwo_cluster_draft
    if draft.acoustics_ready and not reset:return
    value=environment.model(draft)
    if 'acoustics' not in value:raise ValueError('Reload Cluster Data to load acoustic objects')
    draft.mutating=True
    try:
        if reset:
            for ob in objects(draft):bpy.data.objects.remove(ob,do_unlink=True)
        for block,rows in value['acoustics'].items():
            for i,row in enumerate(rows):
                index=value['references'][block][i].get('acoustics',-1)
                create(draft,block,row,value['palettes']['acoustics palette'][index]['key'] if index>=0 else '')
        draft.acoustics_ready=True
    finally:draft.mutating=False
    changed(draft,context);workspaces._visibility.clear()


def geometry(ob,cs):
    p=ob.nwo_acoustic;matrix=ob.matrix_world;axes=matrix.to_3x3();basis=axes.normalized()
    if (axes.determinant()<=0 or min(c.length for c in axes.col)<1e-8 or
        any(abs(basis.col[i].dot(basis.col[j]))>1e-4 for i,j in ((0,1),(0,2),(1,2)))):
        raise ValueError(f'{ob.name}: use positive scale without shear')
    rot=axis_rotation(cs.to_halo_rotation).to_3x3();scale=cs.to_world_scale
    if p.kind==tags.SECTORS:
        if ob.type!='CURVE' or len(ob.data.splines)!=1:raise ValueError('An acoustic sector needs one closed Poly outline')
        data=ob.data;spline=data.splines[0]
        if spline.type!='POLY' or not spline.use_cyclic_u:raise ValueError('Close the acoustic sector Poly outline')
        if ob.modifiers or data.shape_keys or data.extrude or data.bevel_depth or data.offset or data.bevel_object or data.taper_object:
            raise ValueError('Use acoustic sector height and depth instead of curve effects or modifiers')
        if (basis.col[2]-Vector((0,0,1))).length>1e-4:raise ValueError('Acoustic sectors use vertical walls and Z rotation only')
        return tags.rebuild_planes(dict(points=[list(rot@(matrix@point.co.to_3d())*scale) for point in spline.points],
            height=p.height*axes.col[2].length*scale,sink=p.sink*axes.col[2].length*scale))
    if ob.type!='EMPTY':raise ValueError('Keep acoustic transitions as empties')
    result=dict(center=list(rot@matrix.translation*scale),forward=list(rot@basis.col[0]),up=list(rot@basis.col[2]))
    result.update(zip(tags.SCALARS,(p.width*.5*axes.col[1].length*scale,p.transition_height*.5*axes.col[2].length*scale,
        p.offset_0*axes.col[0].length*scale,p.offset_1*axes.col[0].length*scale)))
    tags.validate_shape(tags.TRANSITIONS,result)
    return result


def overlay(draft,model):
    global _sampling
    if not draft.acoustics_ready:return
    old={r['key']:r for rows in model['acoustics'].values() for r in rows}
    rows={b:[] for b in tags.BLOCKS};refs={b:[] for b in tags.BLOCKS};seen=set()
    cs=CoordinateSystem.from_scene(draft.id_data.nwo);_sampling=True
    try:
        ordered=sorted(objects(draft),key=lambda o:(o.nwo_acoustic.order,o.nwo_acoustic.identity))
        for ob in ordered:
            p=ob.nwo_acoustic
            if not p.identity or p.identity in seen:raise ValueError('Duplicate acoustic identity; use Duplicate Acoustic Object')
            seen.add(p.identity)
            if ob.mode=='EDIT':ob.update_from_editmode()
            item=geometry(ob,cs);previous=old.get(p.identity)
            if previous and tags.same_geometry(p.kind,item,previous):item=deepcopy(previous)
            else:
                item.update(key=p.identity,native=previous['native'] if previous else -1,folder=previous['folder'] if previous else -1)
                if p.kind==tags.TRANSITIONS:
                    for side in range(2):item[f'location {side}']=list(tags.INVALID)
            if p.kind==tags.SECTORS:
                keys=[r['key'] for r in model['palettes']['acoustics palette']]
                if p.preset and p.preset not in keys:raise ValueError(f'{ob.name}: choose an available acoustic preset')
                ref={'acoustics':keys.index(p.preset) if p.preset else -1}
            else:
                indices={r['key']:i for i,r in enumerate(model['acoustics'][p.kind])}
                ref=deepcopy(model['references'][p.kind][indices[p.identity]]) if p.identity in indices else {'sample 0':-1,'sample 1':-1}
            rows[p.kind].append(item);refs[p.kind].append(ref)
        for block in tags.BLOCKS:
            pairs=list(zip(rows[block],refs[block]))
            model['acoustics'][block]=[r for r,_ in pairs];model['references'][block]=[r for _,r in pairs]
    finally:_sampling=False


def remap(draft,before,references):
    if not draft.acoustics_ready:return
    palette=environment.snapshot(draft)['acoustics palette']
    indices={r['key']:i for i,r in enumerate(before['acoustics'][tags.SECTORS])}
    for ob in objects(draft):
        p=ob.nwo_acoustic
        if p.kind==tags.SECTORS:
            index=references[tags.SECTORS][indices[p.identity]]['acoustics']
            p.preset=palette[index]['key'] if index>=0 else ''


def selected(context):
    ob=context.object;draft=context.scene.nwo_cluster_draft
    return ob if ob and draft.source and ob.nwo_acoustic.source==draft.source else None


class NWO_OT_AcousticObject(bpy.types.Operator):
    bl_idname='nwo.acoustic_object';bl_label='Edit Acoustic Object';bl_options={'UNDO'}
    action:bpy.props.EnumProperty(items=tuple((v,v.title(),'') for v in ('LOAD','ADD','DUPLICATE','DELETE','SELECT','FRAME','UP','DOWN')))
    kind:bpy.props.EnumProperty(items=tuple((b,LABELS[b],'') for b in tags.BLOCKS))
    identity:bpy.props.StringProperty(options={'HIDDEN'})
    @classmethod
    def poll(cls,context):return environment.editable(context)
    def execute(self,context):
        draft=context.scene.nwo_cluster_draft
        try:
            load(context)
            if self.action=='LOAD':return {'FINISHED'}
            ob=selected(context)
            if self.action=='SELECT':
                ob=next((o for o in objects(draft) if o.nwo_acoustic.identity==self.identity),None)
                if ob is None:raise ValueError('This acoustic object is no longer available')
                context.window_manager.nwo_cluster_browser.view='ACOUSTICS'
                context.window_manager.nwo_acoustic_browser.kind=ob.nwo_acoustic.kind
                select(context,ob);return {'FINISHED'}
            if self.action in {'DUPLICATE','DELETE','FRAME','UP','DOWN'} and ob is None:raise ValueError('Select an acoustic sector or transition')
            if self.action in {'UP','DOWN'}:
                ordered=sorted((o for o in objects(draft) if o.nwo_acoustic.kind==ob.nwo_acoustic.kind),key=lambda o:(o.nwo_acoustic.order,o.nwo_acoustic.identity))
                i=ordered.index(ob);j=i+(-1 if self.action=='UP' else 1)
                if 0<=j<len(ordered):
                    ordered[i],ordered[j]=ordered[j],ordered[i]
                    for index,item in enumerate(ordered):item.nwo_acoustic.order=index
                    changed(draft,context)
                return {'FINISHED'}
            if self.action=='FRAME':
                from .objectives import frame_points
                from .acoustic_preview import vertices
                frame_points(context.screen,vertices(ob),1);return {'FINISHED'}
            if self.action=='DELETE':bpy.data.objects.remove(ob,do_unlink=True)
            elif self.action=='DUPLICATE':
                if len([o for o in objects(draft) if o.nwo_acoustic.kind==ob.nwo_acoustic.kind])>=300:raise ValueError('The acoustic block is full')
                copy=ob.copy()
                if ob.data:copy.data=ob.data.copy();_curves.add(copy.data.session_uid)
                copy.nwo_acoustic.order=max(o.nwo_acoustic.order for o in objects(draft) if o.nwo_acoustic.kind==ob.nwo_acoustic.kind)+1
                copy.nwo_acoustic.identity='new:'+uuid4().hex;collection(draft,copy.nwo_acoustic.kind).objects.link(copy);select(context,copy)
            else:
                value=environment.model(draft)
                if len(value['acoustics'][self.kind])>=300:raise ValueError('The acoustic block is full')
                cs=CoordinateSystem.from_scene(context.scene.nwo);rot=axis_rotation(cs.to_halo_rotation).to_3x3()
                center=rot@context.scene.cursor.location*cs.to_world_scale
                row=dict(key='new:'+uuid4().hex,native=-1,folder=-1)
                if self.kind==tags.SECTORS:
                    row.update(points=[[center.x+x,center.y+y,center.z] for x,y in ((-1,-1),(1,-1),(1,1),(-1,1))],height=2.,sink=0.)
                    tags.rebuild_planes(row)
                else:
                    row.update(center=list(center),forward=[1.,0.,0.],up=[0.,0.,1.])
                    row.update(zip(tags.SCALARS,(1.,1.,1.,1.)))
                    row.update({'location 0':list(tags.INVALID),'location 1':list(tags.INVALID)})
                palette=value['palettes']['acoustics palette'];state=context.window_manager.nwo_cluster_browser
                active=draft.presets[state.environment_active] if 0<=state.environment_active<len(draft.presets) else None
                preset=active.key if active and active.category=='acoustics palette' else palette[0]['key'] if palette else ''
                select(context,create(draft,self.kind,row,preset))
                context.window_manager.nwo_acoustic_browser.kind=self.kind
            changed(draft,context)
        except (ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


def preset_items(self,context):
    global _enum_items
    from .environment_assignments import preset_label
    _enum_items=[('NONE','No override','')]+[(r['key'],preset_label(r,'acoustics palette'),'') for r in environment.snapshot(context.scene.nwo_cluster_draft)['acoustics palette']]
    return _enum_items


class NWO_OT_AcousticPreset(bpy.types.Operator):
    bl_idname='nwo.acoustic_preset';bl_label='Choose Acoustic Preset';bl_options={'UNDO'}
    preset:bpy.props.EnumProperty(items=preset_items)
    @classmethod
    def poll(cls,context):return selected(context) is not None and selected(context).nwo_acoustic.kind==tags.SECTORS
    def invoke(self,context,event):return context.window_manager.invoke_search_popup(self) or {'RUNNING_MODAL'}
    def execute(self,context):
        selected(context).nwo_acoustic.preset='' if self.preset=='NONE' else self.preset
        return {'FINISHED'}


def draw_list(layout,context):
    draft=context.scene.nwo_cluster_draft
    if not draft.acoustics_ready:
        layout.operator('nwo.acoustic_object',text='Load Acoustic Objects',icon='IMPORT').action='LOAD';return
    row=layout.row(align=True)
    for block in tags.BLOCKS:
        op=row.operator('nwo.acoustic_object',text='Add '+('Sector' if block==tags.SECTORS else 'Transition'),icon='ADD');op.action='ADD';op.kind=block
    state=refresh_list(context)
    layout.prop(state,'kind',expand=True)
    row=layout.row();row.template_list('NWO_UL_AcousticObjects','',state,'items',state,'active',rows=7)
    column=row.column(align=True);ob=selected(context)
    column.enabled=ob is not None and ob.nwo_acoustic.kind==state.kind
    column.operator('nwo.acoustic_object',text='',icon='TRIA_UP').action='UP'
    column.operator('nwo.acoustic_object',text='',icon='TRIA_DOWN').action='DOWN'
    if state.kind==tags.SECTORS:layout.label(text='Overlapping sectors use the first match in this order.')
    row=layout.row(align=True);row.enabled=selected(context) is not None
    for action,icon in (('FRAME','VIEWZOOM'),('DUPLICATE','DUPLICATE'),('DELETE','TRASH')):
        row.operator('nwo.acoustic_object',text=action.title(),icon=icon).action=action


def draw_inspector(layout,context):
    ob=selected(context)
    if ob is None:layout.label(text='Select an acoustic sector or transition.');return
    p=ob.nwo_acoustic;layout.prop(ob,'name',text='Name')
    from .environment_assignments import preset_label
    palette=environment.snapshot(context.scene.nwo_cluster_draft)['acoustics palette']
    if p.kind==tags.SECTORS:
        preset=next((r for r in palette if r['key']==p.preset),None)
        row=layout.row(align=True);row.operator_context='INVOKE_DEFAULT'
        row.operator('nwo.acoustic_preset',text=preset_label(preset,'acoustics palette') if preset else 'No override',icon='DOWNARROW_HLT')
        if preset:row.operator('nwo.environment_edit_preset',text='',icon='PREFERENCES').preset=p.preset
        for name in ('height','sink'):layout.prop(p,name)
        layout.label(text='Edit Mode: 3–32 outline points; vertical walls.')
    else:
        for name in ('width','transition_height','offset_0','offset_1'):layout.prop(p,name)
    try:
        value=environment.model(context.scene.nwo_cluster_draft)
        if p.kind==tags.TRANSITIONS:
            i=next(i for i,r in enumerate(value['acoustics'][p.kind]) if r['key']==p.identity)
            for side,label in ((0,'Front'),(1,'Back')):
                index=value['references'][p.kind][i][f'sample {side}'];loc=value['acoustics'][p.kind][i][f'location {side}']
                box=layout.box();box.label(text=f'{label}: '+(preset_label(palette[index],'acoustics palette') if index>=0 else 'No override'))
                box.label(text=f'Sector {loc[0]}' if loc[0]>=0 else f'BSP {loc[1]} · Cluster {loc[2]}' if loc[1]>=0 else 'Outside sectors and BSP space')
    except (ValueError,OSError) as exc:layout.label(text=str(exc),icon='ERROR')


class NWO_PT_AcousticObject(bpy.types.Panel):
    bl_label='Acoustics';bl_space_type='PROPERTIES';bl_region_type='WINDOW';bl_context='object'
    @classmethod
    def poll(cls,context):return selected(context) is not None
    def draw(self,context):draw_inspector(self.layout,context)


@persistent
def update(scene,graph):
    if _sampling:return
    draft=scene.nwo_cluster_draft
    if not draft.acoustics_ready or draft.mutating:return
    count=len(scene.objects);previous=_counts.get(scene.session_uid);_counts[scene.session_uid]=count
    if previous!=count or any((isinstance(u.id,bpy.types.Curve) and u.id.session_uid in _curves) or
        (isinstance(u.id,bpy.types.Object) and u.id.nwo_acoustic.source==draft.source) for u in graph.updates):changed(draft)


@persistent
def restore(*_):
    global _list_key
    from . import acoustic_preview
    _list_key=None
    acoustic_preview.clear();_curves.clear();_counts.clear()
    for scene in bpy.data.scenes:
        draft=scene.nwo_cluster_draft
        if draft.acoustics_ready:
            _curves.update(ob.data.session_uid for ob in objects(draft) if ob.type=='CURVE');changed(draft)


classes=(NWO_AcousticObject,NWO_AcousticListItem,NWO_AcousticBrowser,NWO_UL_AcousticObjects,NWO_OT_AcousticObject,NWO_OT_AcousticPreset,NWO_PT_AcousticObject)

def register():
    global _list_key
    _list_key=None
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.Object.nwo_acoustic=bpy.props.PointerProperty(type=NWO_AcousticObject)
    bpy.types.WindowManager.nwo_acoustic_browser=bpy.props.PointerProperty(type=NWO_AcousticBrowser)
    bpy.app.handlers.depsgraph_update_post.append(update)
    for handlers in (bpy.app.handlers.undo_post,bpy.app.handlers.redo_post,bpy.app.handlers.load_post):handlers.append(restore)
    from . import acoustic_preview
    acoustic_preview.register()

def unregister():
    from . import acoustic_preview
    acoustic_preview.unregister();bpy.app.handlers.depsgraph_update_post.remove(update)
    for handlers in (bpy.app.handlers.undo_post,bpy.app.handlers.redo_post,bpy.app.handlers.load_post):handlers.remove(restore)
    del bpy.types.Object.nwo_acoustic
    del bpy.types.WindowManager.nwo_acoustic_browser
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
