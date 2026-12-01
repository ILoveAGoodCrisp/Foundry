"""Editable paired outlines for Reach local atmosphere and weather volumes."""
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_environment_volumes as tags
from . import environment, workspaces

SOURCE='foundry_environment_source'
_curves=set()
_counts={}
_sampling=False
_enum_items=()


def changed(self=None,context=None):
    owner=getattr(self,'id_data',None)
    scenes=owner.users_scene if isinstance(owner,bpy.types.Object) else (owner,) if isinstance(owner,bpy.types.Scene) else ()
    for scene in scenes:environment.edited(scene.nwo_cluster_draft,context)
    from . import clusters
    clusters.redraw()


class NWO_EnvironmentVolume(bpy.types.PropertyGroup):
    source:bpy.props.StringProperty()
    identity:bpy.props.StringProperty()
    kind:bpy.props.StringProperty()
    preset:bpy.props.StringProperty(update=changed)
    height:bpy.props.FloatProperty(name='Height Above Points',min=0,subtype='DISTANCE',update=changed)
    sink:bpy.props.FloatProperty(name='Depth Below Points',min=0,subtype='DISTANCE',update=changed)
    inner_value:bpy.props.FloatProperty(name='Inner Strength',min=0,max=1,default=1,update=changed)
    outer_value:bpy.props.FloatProperty(name='Outer Strength',min=0,max=1,update=changed)


def objects(draft):
    return [ob for ob in draft.id_data.objects if ob.nwo_environment_volume.source==draft.source]


def collection(draft,block,*,label=None):
    scene=draft.id_data
    parent=next((c for c in scene.collection.children if c.get(SOURCE)==draft.source),None)
    if parent is None:
        parent=bpy.data.collections.new(f'Environment Volumes — {Path(draft.source).stem}')
        parent[SOURCE]=draft.source;scene.collection.children.link(parent)
    label=label or tags.BLOCKS[block][0]
    child=next((c for c in parent.children if c.get('environment_kind')==block),None)
    if child is None:
        child=bpy.data.collections.new(label);child[SOURCE]=draft.source;child['environment_kind']=block;parent.children.link(child)
    return child


def create(draft,block,row,preset):
    cs=CoordinateSystem.from_scene(draft.id_data.nwo)
    data=bpy.data.curves.new(tags.BLOCKS[block][0]+' Volume','CURVE');data.dimensions='3D'
    center=cs.position(row['center'],world_units=True)
    for ring in tags.RINGS:
        spline=data.splines.new('POLY');spline.use_cyclic_u=True;spline.points.add(len(row[ring])-1)
        for point,item in zip(spline.points,row[ring]):point.co=(*(cs.position(item['position'],world_units=True)-center),1)
    ob=bpy.data.objects.new(data.name,data);collection(draft,block).objects.link(ob)
    ob.location=center;ob.display_type='WIRE';ob.hide_render=True;ob.nwo.export_this=False
    ob.lock_rotation=(True,True,False)
    p=ob.nwo_environment_volume;p.source=draft.source;p.kind=block;p.identity=row['key'];p.preset=preset
    p.height=cs.distance(row['height'],world_units=True);p.sink=cs.distance(row['sink'],world_units=True)
    p.inner_value=row['inner value'];p.outer_value=row['outer value']
    _curves.add(data.session_uid)
    return ob


def load(context,*,reset=False):
    draft=context.scene.nwo_cluster_draft
    if draft.volumes_ready and not reset:return
    value=environment.model(draft)
    if 'volumes' not in value:raise ValueError('Reload Cluster Data to load local environment volumes')
    draft.mutating=True
    try:
        if reset:
            for ob in objects(draft):bpy.data.objects.remove(ob,do_unlink=True)
        for block,rows in value['volumes'].items():
            field,palette=tags.BLOCKS[block][1:]
            for i,row in enumerate(rows):
                index=value['references'][block][i][field]
                create(draft,block,row,value['palettes'][palette][index]['key'] if index>=0 else '')
        draft.volumes_ready=True
    finally:draft.mutating=False
    changed(draft,context);workspaces._visibility.clear()


def geometry(ob):
    if ob.type!='CURVE' or len(ob.data.splines)!=2:
        raise ValueError(f'{ob.name}: keep two closed poly outlines, inner first and outer second')
    data=ob.data
    if ob.modifiers or data.shape_keys or data.extrude or data.bevel_depth or data.offset or data.bevel_object or data.taper_object:
        raise ValueError(f'{ob.name}: use the volume height and depth instead of curve effects or modifiers')
    matrix=ob.matrix_world;axes=matrix.to_3x3();basis=axes.normalized()
    if (axes.determinant()<=0 or min(c.length for c in axes.col)<1e-8
        or any(abs(basis.col[i].dot(basis.col[j]))>1e-4 for i,j in ((0,1),(0,2),(1,2)))
        or (basis.col[2]-Vector((0,0,1))).length>1e-4):
        raise ValueError(f'{ob.name}: use positive scale, vertical walls and rotation around Z only')
    rings=[]
    for spline in data.splines:
        if spline.type!='POLY' or not spline.use_cyclic_u:raise ValueError(f'{ob.name}: both boundaries must be closed Poly splines')
        rings.append([matrix@p.co.to_3d() for p in spline.points])
    p=ob.nwo_environment_volume
    return rings,p.height*axes.col[2].length,p.sink*axes.col[2].length


def overlay(draft,model):
    global _sampling
    if not draft.volumes_ready:return
    old={r['key']:r for rows in model['volumes'].values() for r in rows}
    result={b:[] for b in tags.BLOCKS};refs={b:[] for b in tags.BLOCKS}
    cs=CoordinateSystem.from_scene(draft.id_data.nwo);rot=axis_rotation(cs.to_halo_rotation).to_3x3()
    seen=set();_sampling=True
    try:
        for ob in objects(draft):
            p=ob.nwo_environment_volume
            if not p.identity or p.identity in seen:raise ValueError('Duplicate environment volume identity; use Duplicate Volume')
            seen.add(p.identity)
            if ob.mode=='EDIT':ob.update_from_editmode()
            rings,height,sink=geometry(ob)
            previous=old.get(p.identity)
            row=dict(key=p.identity,native=previous['native'] if previous else -1,
                     height=height*cs.to_world_scale,sink=sink*cs.to_world_scale,
                     **{'inner value':p.inner_value,'outer value':p.outer_value})
            for name,points in zip(tags.RINGS,rings):
                row[name]=[dict(position=list((rot@point)*cs.to_world_scale),
                    normal=previous[name][i]['normal'] if previous and len(previous[name])==len(points) else [0.,0.]) for i,point in enumerate(points)]
            if previous and tags.same_geometry(row,previous):row=deepcopy(previous)
            else:tags.rebuild_bounds(row)
            field,palette=tags.BLOCKS[p.kind][1:]
            keys=[r['key'] for r in model['palettes'][palette]]
            if p.preset and p.preset not in keys:raise ValueError(f'{ob.name}: choose an available environment preset')
            result[p.kind].append(row);refs[p.kind].append({field:keys.index(p.preset) if p.preset else -1})
        # Preserve tag order; selection and Outliner sorting cannot renumber volumes.
        for block,rows in result.items():
            order={r['key']:i for i,r in enumerate(model['volumes'][block])}
            pairs=sorted(zip(rows,refs[block]),key=lambda pair:(order.get(pair[0]['key'],1000),pair[0]['key']))
            result[block]=[r for r,_ in pairs];refs[block]=[r for _,r in pairs]
        model['volumes']=result;model['references'].update(refs)
        tags.validate(model)
    finally:_sampling=False


def remap(draft,before,references):
    if not draft.volumes_ready:return
    palettes=environment.snapshot(draft)
    by_key={r['key']:(block,i) for block,rows in before['volumes'].items() for i,r in enumerate(rows)}
    for ob in objects(draft):
        p=ob.nwo_environment_volume;block,i=by_key[p.identity]
        field,palette=tags.BLOCKS[block][1:];index=references[block][i][field]
        p.preset=palettes[palette][index]['key'] if index>=0 else ''


def selected(context):
    ob=context.object
    draft=context.scene.nwo_cluster_draft
    return ob if ob and ob.nwo_environment_volume.source==draft.source and draft.source else None


def select(context,ob):
    if context.object and context.object.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
    for item in context.selected_objects:item.select_set(False)
    ob.hide_set(False);ob.select_set(True);context.view_layer.objects.active=ob


class NWO_OT_EnvironmentVolume(bpy.types.Operator):
    bl_idname='nwo.environment_volume'
    bl_label='Edit Local Environment Volume'
    bl_options={'UNDO'}
    action:bpy.props.EnumProperty(items=tuple((a,a.title(),'') for a in ('LOAD','ADD','DUPLICATE','DELETE','SELECT','FRAME')))
    kind:bpy.props.EnumProperty(items=tuple((b,v[0],'') for b,v in tags.BLOCKS.items()))
    identity:bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls,context):return environment.editable(context)

    def execute(self,context):
        draft=context.scene.nwo_cluster_draft
        try:
            load(context)
            if self.action=='LOAD':return {'FINISHED'}
            if self.action=='SELECT':
                ob=next((o for o in objects(draft) if o.nwo_environment_volume.identity==self.identity),None)
                if ob is None:raise ValueError('This volume is no longer available')
                select(context,ob)
                return {'FINISHED'}
            ob=selected(context)
            if self.action in {'DUPLICATE','DELETE','FRAME'} and ob is None:raise ValueError('Select a local environment volume')
            if self.action=='FRAME':
                from .objectives import frame_points
                rings,height,sink=geometry(ob)
                frame_points(context.screen,[p+Vector((0,0,z)) for ring in rings for p in ring for z in (-sink,height)],1)
                return {'FINISHED'}
            if self.action=='DELETE':bpy.data.objects.remove(ob,do_unlink=True)
            elif self.action=='DUPLICATE':
                value=environment.model(draft);block=ob.nwo_environment_volume.kind
                if len(value['volumes'][block])>=100:raise ValueError('This volume category is full')
                copy=ob.copy();copy.data=ob.data.copy();copy.nwo_environment_volume.identity='new:'+uuid4().hex
                collection(draft,block).objects.link(copy);_curves.add(copy.data.session_uid);select(context,copy)
            else:
                value=environment.model(draft)
                if len(value['volumes'][self.kind])>=100:raise ValueError('This volume category is full')
                cs=CoordinateSystem.from_scene(context.scene.nwo);rot=axis_rotation(cs.to_halo_rotation).to_3x3()
                center=rot@context.scene.cursor.location*cs.to_world_scale
                row=dict(key='new:'+uuid4().hex,native=-1,height=1.,sink=0.,**{'inner value':1.,'outer value':0.})
                for name,size in zip(tags.RINGS,(1.,1.5)):
                    row[name]=[dict(position=[center.x+x*size,center.y+y*size,center.z],normal=[0.,0.]) for x,y in ((-1,-1),(1,-1),(1,1),(-1,1))]
                tags.rebuild_bounds(row)
                palette=tags.BLOCKS[self.kind][2];state=context.window_manager.nwo_cluster_browser
                active=draft.presets[state.environment_active] if 0<=state.environment_active<len(draft.presets) else None
                preset=active.key if active and active.category==palette else next((r['key'] for r in value['palettes'][palette]),'')
                select(context,create(draft,self.kind,row,preset))
            changed(draft,context)
        except (ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


def preset_items(self,context):
    global _enum_items
    ob=selected(context) if context else None
    if ob:
        palette=tags.BLOCKS[ob.nwo_environment_volume.kind][2]
        value=environment.snapshot(context.scene.nwo_cluster_draft)
        from .environment_assignments import preset_label
        _enum_items=[('NONE','No override','')]+[(r['key'],preset_label(r,palette),'') for r in value[palette]]
    return _enum_items


class NWO_OT_EnvironmentVolumePreset(bpy.types.Operator):
    bl_idname='nwo.environment_volume_preset';bl_label='Choose Volume Preset';bl_options={'UNDO'}
    preset:bpy.props.EnumProperty(items=preset_items)
    @classmethod
    def poll(cls,context):return selected(context) is not None
    def invoke(self,context,event):return context.window_manager.invoke_search_popup(self) or {'RUNNING_MODAL'}
    def execute(self,context):
        selected(context).nwo_environment_volume.preset='' if self.preset=='NONE' else self.preset
        return {'FINISHED'}


def draw_list(layout,context):
    draft=context.scene.nwo_cluster_draft
    if not draft.volumes_ready:
        layout.operator('nwo.environment_volume',text='Load Local Volumes',icon='IMPORT').action='LOAD';return
    row=layout.row(align=True)
    for block in tags.BLOCKS:
        op=row.operator('nwo.environment_volume',text='Add '+tags.BLOCKS[block][0],icon='ADD');op.action='ADD';op.kind=block
    for ob in objects(draft):
        op=layout.operator('nwo.environment_volume',text=ob.name,icon='CURVE_DATA',depress=ob==context.object)
        op.action='SELECT';op.identity=ob.nwo_environment_volume.identity
    row=layout.row(align=True);row.enabled=selected(context) is not None
    row.operator('nwo.environment_volume',text='Frame',icon='VIEWZOOM').action='FRAME'
    row.operator('nwo.environment_volume',text='Duplicate',icon='DUPLICATE').action='DUPLICATE'
    row.operator('nwo.environment_volume',text='Delete',icon='TRASH').action='DELETE'


def draw_inspector(layout,context):
    ob=selected(context)
    if ob is None:layout.label(text='Select an atmosphere or weather volume.');return
    p=ob.nwo_environment_volume
    layout.prop(ob,'name',text='Name')
    from .environment_assignments import preset_label
    palette=tags.BLOCKS[p.kind][2]
    row=next((r for r in environment.snapshot(context.scene.nwo_cluster_draft)[palette] if r['key']==p.preset),None)
    line=layout.row(align=True);line.operator_context='INVOKE_DEFAULT'
    line.operator('nwo.environment_volume_preset',text=preset_label(row,palette) if row else 'No override',icon='DOWNARROW_HLT')
    if row:line.operator('nwo.environment_edit_preset',text='',icon='PREFERENCES').preset=p.preset
    for name in ('height','sink','inner_value','outer_value'):layout.prop(p,name)
    layout.label(text='Edit Mode: inner outline first, outer outline second.')
    layout.label(text='Use convex outlines; keep inner inside outer.')
    try:environment.model(context.scene.nwo_cluster_draft)
    except ValueError as exc:layout.label(text=str(exc),icon='ERROR')


class NWO_PT_EnvironmentVolume(bpy.types.Panel):
    bl_label='Local Environment Volume';bl_space_type='PROPERTIES';bl_region_type='WINDOW';bl_context='object'
    @classmethod
    def poll(cls,context):return selected(context) is not None
    def draw(self,context):draw_inspector(self.layout,context)


@persistent
def update(scene,graph):
    if _sampling:return
    draft=scene.nwo_cluster_draft
    if not draft.volumes_ready or draft.mutating:return
    count=len(scene.objects);previous=_counts.get(scene.session_uid);_counts[scene.session_uid]=count
    if previous!=count or any((isinstance(u.id,bpy.types.Curve) and u.id.session_uid in _curves)
        or (isinstance(u.id,bpy.types.Object) and u.id.nwo_environment_volume.source==draft.source) for u in graph.updates):
        changed(draft)


@persistent
def restore(*_):
    from . import environment_volume_preview
    environment_volume_preview.clear()
    _curves.clear();_counts.clear()
    for scene in bpy.data.scenes:
        draft=scene.nwo_cluster_draft
        if draft.volumes_ready:
            _curves.update(ob.data.session_uid for ob in objects(draft) if ob.type=='CURVE')
            changed(draft)


classes=(NWO_EnvironmentVolume,NWO_OT_EnvironmentVolume,NWO_OT_EnvironmentVolumePreset,NWO_PT_EnvironmentVolume)

def register():
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.Object.nwo_environment_volume=bpy.props.PointerProperty(type=NWO_EnvironmentVolume)
    bpy.app.handlers.depsgraph_update_post.append(update)
    for handlers in (bpy.app.handlers.undo_post,bpy.app.handlers.redo_post,bpy.app.handlers.load_post):handlers.append(restore)
    from . import environment_volume_preview
    environment_volume_preview.register()

def unregister():
    from . import environment_volume_preview
    environment_volume_preview.unregister()
    bpy.app.handlers.depsgraph_update_post.remove(update)
    for handlers in (bpy.app.handlers.undo_post,bpy.app.handlers.redo_post,bpy.app.handlers.load_post):handlers.remove(restore)
    del bpy.types.Object.nwo_environment_volume
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
