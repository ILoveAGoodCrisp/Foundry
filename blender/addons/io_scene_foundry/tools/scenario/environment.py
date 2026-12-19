"""Environment preset list/inspector and explicit cluster reconciliation."""
from copy import deepcopy
import json
from pathlib import Path
import uuid
import bpy

from ...tags import scenario_environment as tags, scenario_cluster_reconcile as reconcile
from ...file_browser import tag_file_filter
from ..game_view_sapien_clusters import changed

_cache={}
_pending_cache={}


def edited(self=None, context=None):
    scene=getattr(self,'id_data',None)
    draft=getattr(scene,'nwo_cluster_draft',None)
    if draft is not None:
        if draft.mutating:return
        draft.token=uuid.uuid4().hex
    changed(self,context)


class NWO_EnvironmentPreset(bpy.types.PropertyGroup):
    key: bpy.props.StringProperty()
    native: bpy.props.IntProperty(default=-1)
    category: bpy.props.StringProperty()


for palette in tags.PALETTES:
    for f in tags.fields(palette):
        if f.property in NWO_EnvironmentPreset.__annotations__:continue
        kwargs=dict(name=f.path[-1].replace(' DEPRICATED','').title(),update=edited)
        if f.kind in {'string_id','tag_reference'}:prop=bpy.props.StringProperty(**kwargs)
        elif f.kind.endswith('_flags'):
            prop=bpy.props.EnumProperty(**kwargs,items=tuple((s,s.title(),'',1<<i) for i,s in enumerate(f.options)),options={'ENUM_FLAG'})
        elif f.kind.endswith('_enum'):
            prop=bpy.props.EnumProperty(**kwargs,items=tuple((s,s.title(),'') for s in f.options))
        else:prop=bpy.props.FloatProperty(**kwargs)
        NWO_EnvironmentPreset.__annotations__[f.property]=prop


def snapshot(draft):
    result={p:[] for p in tags.PALETTES}
    for row in draft.presets:
        values={f.key:(sorted(getattr(row,f.property)) if f.kind.endswith('_flags') else getattr(row,f.property))
                for f in tags.fields(row.category)}
        result[row.category].append(dict(key=row.key,native=row.native,fields=values))
    return result


def hydrate(draft, model):
    draft.mutating=True
    try:
        draft.presets.clear()
        for palette,rows in model['palettes'].items():
            for item in rows:
                row=draft.presets.add();row.category=palette;row.key=item['key'];row.native=item['native']
                for f in tags.fields(palette):
                    v=item['fields'][f.key]
                    setattr(row,f.property,set(v) if f.kind.endswith('_flags') else v)
        draft.base_model=tags.encode(model);draft.repairs='';draft.environment_references='';draft.environment_ready=True
    finally:draft.mutating=False
    edited(draft)


def model(draft):
    key=draft.as_pointer(),draft.token,draft.revision
    if key not in _cache:
        value=json.loads(draft.base_model)
        value['palettes']=snapshot(draft)
        if draft.repairs:value['clusters'].update(json.loads(draft.repairs))
        if draft.environment_references:value['references']=json.loads(draft.environment_references)
        from . import environment_volumes, acoustics, clusters
        before=json.loads(draft.base_model)
        environment_volumes.overlay(draft,value)
        acoustics.overlay(draft,value)
        if draft.changes:value=tags.overlay(value,clusters.snapshot(draft))
        acoustics.tags.rebuild(value,Path(draft.root),before)
        _cache.clear();_cache[key]=value
    return deepcopy(_cache[key])


def pending(draft):
    if not draft.environment_ready:return bool(draft.changes)
    key=draft.as_pointer(),draft.token,draft.revision
    if key not in _pending_cache:
        try:value=model(draft)
        except ValueError:return True
        base=json.loads(draft.base_model)
        _pending_cache.clear()
        _pending_cache[key]=bool(draft.changes or draft.repairs or draft.environment_references or value['palettes']!=base['palettes']
            or value.get('acoustics')!=base.get('acoustics') or value.get('volumes')!=base.get('volumes') or value.get('references')!=base.get('references'))
    return _pending_cache[key]


class NWO_UL_EnvironmentPresets(bpy.types.UIList):
    def draw_item(self,context,layout,data,item,icon,active_data,active_propname,index):
        name=next(f for f in tags.fields(item.category) if f.key=='name')
        label=getattr(item,name.property) or next((Path(getattr(item,f.property)).stem for f in tags.fields(item.category)
                                                  if f.kind=='tag_reference' and getattr(item,f.property)), 'Unnamed')
        layout.label(text=label,icon='WORLD_DATA')

    def filter_items(self,context,data,propname):
        category=context.window_manager.nwo_cluster_browser.environment_category
        return [self.bitflag_filter_item if row.category==category else 0 for row in data.presets],[]


def category_changed(state,context):
    draft=context.scene.nwo_cluster_draft
    state.environment_active=next((i for i,r in enumerate(draft.presets) if r.category==state.environment_category),-1)


def editable(context):
    scene=context.scene
    draft=getattr(scene,'nwo_cluster_draft',None)
    return draft is not None and draft.environment_ready and scene.library is None and scene.override_library is None


class NWO_OT_EnvironmentPreset(bpy.types.Operator):
    bl_idname='nwo.environment_preset'
    bl_label='Add Environment Preset'
    bl_options={'UNDO'}
    duplicate:bpy.props.BoolProperty(default=False,options={'SKIP_SAVE'})

    @classmethod
    def poll(cls,context):return editable(context)

    def execute(self,context):
        state=context.window_manager.nwo_cluster_browser;draft=context.scene.nwo_cluster_draft
        category=state.environment_category
        value=model(draft)
        name=next((f'Preset {i}' for i in range(1,129) if all(r['fields']['name']!=f'Preset {i}' for r in value['palettes'][category])), 'Preset')
        fields=tags.new_values(category,name)
        if self.duplicate:
            if not 0<=state.environment_active<len(draft.presets):return {'CANCELLED'}
            selected=draft.presets[state.environment_active]
            if selected.category!=category:return {'CANCELLED'}
            fields=next(r['fields'] for r in value['palettes'][category] if r['key']==selected.key).copy();fields['name']=name
        item=dict(key='new:'+uuid.uuid4().hex,native=-1,fields=fields)
        value['palettes'][category].append(item)
        try:tags.validate(value)
        except ValueError as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        row=draft.presets.add();row.category=category;row.key=item['key'];row.native=-1
        for f in tags.fields(category):setattr(row,f.property,set(fields[f.key]) if f.kind.endswith('_flags') else fields[f.key])
        state.environment_active=len(draft.presets)-1;edited(draft,context)
        return {'FINISHED'}


class NWO_OT_EnvironmentTag(bpy.types.Operator):
    bl_idname='nwo.environment_tag'
    bl_label='Choose Environment Tag'
    bl_options={'UNDO','INTERNAL'}
    filepath:bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob:bpy.props.StringProperty(options={'HIDDEN'})
    preset:bpy.props.StringProperty(options={'HIDDEN'})
    field:bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls,context):return editable(context)

    def invoke(self,context,event):
        draft=context.scene.nwo_cluster_draft
        row=next((r for r in draft.presets if r.key==self.preset),None)
        f=next((f for f in tags.fields(row.category) if f.key==self.field),None) if row else None
        if f is None:return {'CANCELLED'}
        self.filepath=str(Path(draft.root)/getattr(row,f.property))
        self.filter_glob=tag_file_filter(*f.extensions)
        context.window_manager.fileselect_add(self);return {'RUNNING_MODAL'}

    def execute(self,context):
        draft=context.scene.nwo_cluster_draft
        try:
            row=next(r for r in draft.presets if r.key==self.preset)
            f=next(f for f in tags.fields(row.category) if f.key==self.field)
            path=Path(self.filepath).absolute().relative_to(Path(draft.root).absolute()).as_posix()
            value=model(draft);item=next(r for r in value['palettes'][row.category] if r['key']==row.key)
            item['fields'][f.key]=path;tags.validate(value)
            setattr(row,f.property,path)
        except (ValueError,StopIteration) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_ReconcileClusters(bpy.types.Operator):
    bl_idname='nwo.reconcile_clusters'
    bl_label='Reconcile Cluster Records'
    bl_description='Rebuild this BSP’s scenario records using Sapien’s nearest-centroid mapping; Save Scenario Tag keeps the result'
    bl_options={'UNDO'}

    @classmethod
    def poll(cls,context):return editable(context)

    def prepare(self,context):
        from . import clusters
        state=clusters.browser(context);bsp=clusters.selected_bsp(state) if state else None
        if bsp is None or clusters._geometry is None:raise ValueError('Load a compiled BSP first')
        draft=context.scene.nwo_cluster_draft
        current=tags.overlay(model(draft),clusters.snapshot(draft))
        geometry=reconcile.compiled(draft.root,bsp.path,clusters._geometry.stamp)
        row,indices=reconcile.reconcile(current['clusters'][clusters.tags.key(bsp.path)],geometry)
        return draft,bsp,row,indices

    def invoke(self,context,event):
        try:
            _,_,row,indices=self.prepare(context)
            self.summary=f'{len(indices)} compiled clusters: {sum(i>=0 for i in indices)} mapped, {sum(i<0 for i in indices)} use defaults.'
        except (ValueError,OSError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self,width=440)

    def draw(self,context):
        self.layout.label(text=getattr(self,'summary','Rebuild scenario cluster records.'))
        self.layout.label(text='Uses the closest saved centroid for each compiled cluster.')

    def execute(self,context):
        from . import clusters
        try:
            draft,bsp,row,indices=self.prepare(context)
            repairs=json.loads(draft.repairs or '{}');repairs[clusters.tags.key(bsp.path)]=row
            draft.repairs=tags.encode(repairs)
            for i in range(len(draft.changes)-1,-1,-1):
                if clusters.tags.key(draft.changes[i].bsp)==clusters.tags.key(bsp.path):draft.changes.remove(i)
            edited(draft,context);clusters.redraw()
        except (ValueError,OSError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


def draw_list(layout,context):
    state=context.window_manager.nwo_cluster_browser;draft=context.scene.nwo_cluster_draft
    layout.prop(state,'environment_category',text='Presets')
    layout.template_list('NWO_UL_EnvironmentPresets','',draft,'presets',state,'environment_active',rows=8)
    row=layout.row(align=True)
    row.operator('nwo.environment_preset',text='New',icon='ADD')
    row=row.row(align=True)
    row.enabled=0<=state.environment_active<len(draft.presets) and draft.presets[state.environment_active].category==state.environment_category
    row.operator('nwo.environment_preset',text='Duplicate',icon='DUPLICATE').duplicate=True
    row.operator_context='INVOKE_DEFAULT'
    row.operator('nwo.environment_assign',text='Remove',icon='TRASH').remove=True
    layout.prop_search(state,'bsp',state,'bsps')


def draw_inspector(layout,context):
    layout.use_property_split=True
    layout.use_property_decorate=False
    state=context.window_manager.nwo_cluster_browser;draft=context.scene.nwo_cluster_draft
    if not 0<=state.environment_active<len(draft.presets):layout.label(text='Select an environment preset.');return
    row=draft.presets[state.environment_active]
    if row.category!=state.environment_category:layout.label(text='Select an environment preset.');return
    last=None;box=layout
    for f in tags.fields(row.category):
        if 'DEPRICATED' in f.key:continue
        if len(f.path)>1 and f.path[0]!=last:
            last=f.path[0];box=layout.box();box.label(text=last.title())
        if f.kind.endswith('_flags'):
            for flag in f.options:box.prop_enum(row,f.property,flag,text=flag.title())
            continue
        line=box.row(align=True)
        if row.category=='camera fx palette':
            flag={'forced exposure':'force exposure','forced auto-exposure screen brightness':'force auto-exposure',
                  'exposure min':'override exposure bounds','exposure max':'override exposure bounds',
                  'inherent bloom':'override inherent bloom','bloom intensity':'override bloom intensity'}.get(f.key)
            flags=next(x for x in tags.fields(row.category) if x.key=='flags')
            if flag:line.enabled=flag in getattr(row,flags.property)
        line.prop(row,f.property)
        if f.kind=='tag_reference':
            op=line.operator('nwo.environment_tag',text='',icon='FILE_FOLDER');op.preset=row.key;op.field=f.key
    from .environment_assignments import draw_usage
    draw_usage(layout,context)


classes=(NWO_EnvironmentPreset,NWO_UL_EnvironmentPresets,NWO_OT_EnvironmentPreset,NWO_OT_EnvironmentTag,NWO_OT_ReconcileClusters)
