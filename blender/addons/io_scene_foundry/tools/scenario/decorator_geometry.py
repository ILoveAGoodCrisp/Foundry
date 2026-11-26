"""Optional shared geometry previews; raw decorator point attributes author tags.

Only this display modifier is accepted by the authoring sampler. It never
changes the point data, instances never become scenario objects, and no Python
timer scans placements to keep the preview in sync.
"""
from hashlib import sha256
import json
from pathlib import Path

import bpy
import numpy as np
from bpy.app.handlers import persistent

from ...tags import scenario_decorator_geometry as model
from ...bitmap_color_space import set_bitmap_color_space

OWNER='foundry_decorator_geometry'
VERSION=1
GRAPH_VERSION=2
_job=None


def owned(data):return data.get(OWNER)==VERSION


def is_preview(modifier):
    return modifier.type=='NODES' and modifier.node_group is not None and owned(modifier.node_group)


def preview(ob):return next((m for m in ob.modifiers if is_preview(m)),None)


def live_scene():
    from .. import game_view
    view=game_view._live
    try:
        scene=view.window.scene if view is not None else None
        return scene if scene is not None and scene.name==view.scene_name else None
    except ReferenceError:return None


def visibility(scene,live):
    """Engine Live View already renders these models; don't evaluate them twice."""
    from . import decorators as editor
    try:
        draft=editor.draft_for(scene)
        if not draft or not draft.collection:return
        for ob in editor.objects(draft):
            modifier=preview(ob)
            if modifier and modifier.show_viewport==live:modifier.show_viewport=not live
    except ReferenceError:pass  # A load/undo may have removed the old scene.


@persistent
def sync_visibility(*args):
    active=live_scene()
    for scene in bpy.data.scenes:visibility(scene,scene==active)


def cleanup():
    """Only remove unreferenced IDs created by this preview feature."""
    for group in tuple(bpy.data.node_groups):
        if owned(group) and group.users==0:bpy.data.node_groups.remove(group)
    for collection in tuple(bpy.data.collections):
        if owned(collection) and collection.users==0:bpy.data.collections.remove(collection)
    for database in (bpy.data.objects,bpy.data.meshes,bpy.data.materials,bpy.data.images):
        for data in tuple(database):
            if owned(data) and data.users==0:database.remove(data)


def detach(ob):
    removed=False
    for modifier in tuple(ob.modifiers):
        if is_preview(modifier):ob.modifiers.remove(modifier);removed=True
    return removed


def clear_draft(draft):
    from . import decorators as editor
    if _job and _job.source[3]==draft.collection:_job.cancel(bpy.context)
    for ob in editor.objects(draft):detach(ob)
    cleanup()


def reconcile(draft, catalog):
    """Never show a replaced tag using the previous tag's model."""
    from . import decorators as editor
    if _job and _job.source[3]==draft.collection:_job.cancel(bpy.context)
    paths={row.uid:row.path for row in catalog.sets}
    removed=False
    for ob in editor.objects(draft):
        current=preview(ob)
        if current and current.node_group.get('path')!=paths.get(ob.get(editor.ROW)):removed=detach(ob) or removed
    if removed:
        draft.preview_status='Tag changed · refresh Geometry Preview'
        cleanup()


def key(root,path,signature):
    return sha256(json.dumps((GRAPH_VERSION,str(Path(root).resolve()),path,signature),sort_keys=True).encode()).hexdigest()


def material(asset,root):
    result=bpy.data.materials.new(Path(asset.path).stem+' · decorator preview');result[OWNER]=VERSION
    result.diffuse_color=(.45,.45,.45,1);result.use_nodes=True
    nodes=result.node_tree.nodes;links=result.node_tree.links;nodes.clear()
    output=nodes.new('ShaderNodeOutputMaterial');shader=nodes.new('ShaderNodeBsdfPrincipled')
    shader.inputs['Roughness'].default_value=.8;links.new(shader.outputs['BSDF'],output.inputs['Surface'])
    attribute=nodes.new('ShaderNodeAttribute');attribute.attribute_type='INSTANCER'
    attribute.attribute_name='foundry_decorator_tint'
    tint=nodes.new('ShaderNodeMixRGB');tint.blend_type='MIX';tint.inputs[1].default_value=(1,1,1,1)
    links.new(attribute.outputs['Alpha'],tint.inputs[0]);links.new(attribute.outputs['Color'],tint.inputs[2])
    color=nodes.new('ShaderNodeMixRGB');color.blend_type='MULTIPLY';color.inputs[0].default_value=1
    color.inputs[1].default_value=result.diffuse_color;links.new(tint.outputs[0],color.inputs[2])
    links.new(color.outputs[0],shader.inputs['Base Color'])
    warning=''
    if asset.texture:
        try:
            width,height,pixels,space=model.texture_pixels(root,asset.texture)
            image=bpy.data.images.new(Path(asset.texture).stem+' · decorator preview',width,height,alpha=True)
            image[OWNER]=VERSION;image['source_bitmap']=asset.texture;set_bitmap_color_space(image,space)
            image.alpha_mode='CHANNEL_PACKED';image.pixels.foreach_set(pixels.ravel());image.update();image.pack()
            texture=nodes.new('ShaderNodeTexImage');texture.image=image
            links.new(texture.outputs['Color'],color.inputs[1])
            if asset.transparent:
                clip=nodes.new('ShaderNodeMath');clip.operation='GREATER_THAN';clip.inputs[1].default_value=.3
                links.new(texture.outputs['Alpha'],clip.inputs[0]);links.new(clip.outputs[0],shader.inputs['Alpha'])
                result.surface_render_method='DITHERED'
        except (OSError,RuntimeError,ValueError,IndexError,TypeError) as exc:
            warning='Texture unavailable; using a neutral preview: '+str(exc)
    return result,warning


def mesh(item,name,mat):
    data=bpy.data.meshes.new(name);data[OWNER]=VERSION
    if item is not None:
        data.from_pydata(item.positions.tolist(),[],item.triangles.tolist());data.update()
        uv=data.uv_layers.new(name='UVMap');indices=np.empty(len(data.loops),dtype=np.int32)
        data.loops.foreach_get('vertex_index',indices);uv.data.foreach_set('uv',item.texcoords[indices].ravel())
        data.polygons.foreach_set('use_smooth',np.ones(len(data.polygons),dtype=bool))
        data.normals_split_custom_set_from_vertices(item.normals.tolist());data.materials.append(mat)
    ob=bpy.data.objects.new(name,data);ob[OWNER]=VERSION;ob.nwo.export_this=False
    ob.hide_select=True
    return ob


def graph(asset,assets,cache_key,root):
    group=bpy.data.node_groups.new(Path(asset.path).stem+' · decorator preview','GeometryNodeTree')
    group[OWNER]=VERSION;group['key']=cache_key;group['path']=asset.path;group['root']=str(Path(root).resolve())
    group['graph_version']=GRAPH_VERSION
    group['signature']=json.dumps(asset.signature)
    group.interface.new_socket(name='Geometry',in_out='INPUT',socket_type='NodeSocketGeometry')
    group.interface.new_socket(name='Geometry',in_out='OUTPUT',socket_type='NodeSocketGeometry')
    units=group.interface.new_socket(name='Scene Unit Scale',in_out='INPUT',socket_type='NodeSocketFloat')
    units.default_value=1.;units.min_value=1e-9;units.hide_in_modifier=True;group['unit_socket']=units.identifier
    nodes=group.nodes;links=group.links
    def link(source,target):links.new(source,target)
    def attribute(name,kind):
        node=nodes.new('GeometryNodeInputNamedAttribute');node.data_type=kind
        node.inputs['Name'].default_value='foundry_decorator_'+name
        return node.outputs['Attribute']
    def math(operation,a,b):
        node=nodes.new('ShaderNodeMath');node.operation=operation
        for socket,source in zip(node.inputs,(a,b)):
            if isinstance(source,(int,float)):socket.default_value=source
            else:link(source,socket)
        return node.outputs[0]
    source=nodes.new('NodeGroupInput');output=nodes.new('NodeGroupOutput')
    collection=nodes.new('GeometryNodeCollectionInfo');collection.inputs['Collection'].default_value=assets
    collection.inputs['Separate Children'].default_value=True;collection.inputs['Reset Children'].default_value=True
    instance=nodes.new('GeometryNodeInstanceOnPoints');instance.inputs['Pick Instance'].default_value=True
    link(source.outputs['Geometry'],instance.inputs['Points']);link(collection.outputs['Instances'],instance.inputs['Instance'])
    kind=attribute('type','INT');link(kind,instance.inputs['Instance Index'])
    lookup=nodes.new('GeometryNodeIndexSwitch');lookup.data_type='FLOAT';lookup.index_switch_items.clear()
    for item in asset.types:lookup.index_switch_items.new()
    link(kind,lookup.inputs['Index'])
    for i,item in enumerate(asset.types):lookup.inputs[str(i)].default_value=item.scale if item.valid else 0
    # Sapien clamps the final authored scale, including a cloud's Object Mode
    # scale. Cancel that scale locally after clamping so the object matrix
    # cannot enlarge a clamped two-world-unit instance a second time.
    own=nodes.new('GeometryNodeSelfObject');info=nodes.new('GeometryNodeObjectInfo');info.transform_space='ORIGINAL'
    link(own.outputs['Self Object'],info.inputs['Object'])
    length=nodes.new('ShaderNodeVectorMath');length.operation='LENGTH';link(info.outputs['Scale'],length.inputs[0])
    ratio=math('DIVIDE',math('DIVIDE',length.outputs['Value'],3**.5),source.outputs['Scene Unit Scale'])
    ratio=math('MAXIMUM',ratio,1e-9)
    scale=attribute('scale','FLOAT');product=math('MULTIPLY',math('MULTIPLY',scale,lookup.outputs['Output']),ratio)
    clamped=math('MINIMUM',math('MAXIMUM',product,.001),2.)
    link(math('DIVIDE',clamped,ratio),instance.inputs['Scale'])
    separate=nodes.new('FunctionNodeSeparateColor');link(attribute('rotation','FLOAT_COLOR'),separate.inputs['Color'])
    rotation=nodes.new('FunctionNodeQuaternionToRotation')
    for channel,component in (('Red','X'),('Green','Y'),('Blue','Z'),('Alpha','W')):
        link(separate.outputs[channel],rotation.inputs[component])
    link(rotation.outputs['Rotation'],instance.inputs['Rotation'])
    squared=[math('MULTIPLY',separate.outputs[c],separate.outputs[c]) for c in ('Red','Green','Blue','Alpha')]
    norm=math('ADD',math('ADD',squared[0],squared[1]),math('ADD',squared[2],squared[3]))
    valid=math('MULTIPLY',math('GREATER_THAN',kind,-1),math('LESS_THAN',kind,len(asset.types)))
    valid=math('MULTIPLY',valid,math('LESS_THAN',math('ABSOLUTE',math('SUBTRACT',norm,1),0),.01))
    valid=math('MULTIPLY',valid,math('LESS_THAN',math('ABSOLUTE',scale,0),1e20))
    position=nodes.new('GeometryNodeInputPosition');length=nodes.new('ShaderNodeVectorMath');length.operation='LENGTH'
    link(position.outputs[0],length.inputs[0]);valid=math('MULTIPLY',valid,math('LESS_THAN',length.outputs['Value'],1e12))
    link(valid,instance.inputs['Selection']);link(instance.outputs['Instances'],output.inputs['Geometry'])
    source.location=(-1000,400);collection.location=(-1000,200);instance.location=(0,300);output.location=(240,300)
    return group


def prepare(root,path):
    path,_,_,signature=model.dependencies(root,path);cache_key=key(root,path,signature)
    existing=next((g for g in bpy.data.node_groups if owned(g) and g.get('key')==cache_key),None)
    if existing:return existing,''
    asset=model.load(root,path);assets=bpy.data.collections.new(Path(path).stem+' · preview models');assets[OWNER]=VERSION
    mat,warning=material(asset,root)
    for index,item in enumerate(asset.geometry):assets.objects.link(mesh(item,f'{index:03}_{asset.types[index].name}',mat))
    # A missing bitmap can fall back safely, but a missing/changing model never
    # replaces an already visible preview with a partial import.
    if model.stamp(root,[p for p,_,_ in asset.signature])!=asset.signature:
        raise ValueError('Decorator dependencies changed while loading. Refresh Geometry Preview.')
    return graph(asset,assets,cache_key,root),warning


def unit_input(modifier):
    identifier=modifier.node_group.get('unit_socket')
    if not identifier:return None
    value=getattr(modifier.properties.inputs,identifier,None)
    if value is None:
        bpy.context.view_layer.update()
        value=getattr(modifier.properties.inputs,identifier,None)
    if value is None:raise ValueError('Blender did not expose the decorator preview unit input.')
    return value


def attach(ob,group,*,scene=None):
    from ...coordinate_system import CoordinateSystem
    scene=scene or bpy.context.scene
    modifier=preview(ob)
    if modifier is None:modifier=ob.modifiers.new('Decorator Geometry Preview','NODES')
    modifier.node_group=group;modifier.show_in_editmode=True
    modifier.show_viewport=scene!=live_scene()
    units=unit_input(modifier)
    if units is not None:units.value=1/CoordinateSystem.from_scene(scene.nwo).to_world_scale
    ob.update_tag()


class NWO_OT_DecoratorGeometry(bpy.types.Operator):
    bl_idname='nwo.decorator_geometry_preview'
    bl_label='Decorator Geometry Preview'
    bl_description=('Optional shared model instances in normal Blender views. Preview materials use the decorator texture and tint; '
                    'Live View supplies engine lighting, billboarding and wind. Models pause during Live View to preserve performance')
    bl_options={'UNDO'}
    action:bpy.props.EnumProperty(items=(('TOGGLE','Geometry Preview',''),('REFRESH','Refresh Geometry',''),
                                        ('CLEAR_ALL','Hide All Geometry','')),default='TOGGLE',options={'HIDDEN','SKIP_SAVE'})
    all_sets:bpy.props.BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})

    @classmethod
    def poll(cls,context):
        from . import decorators as editor
        draft=editor.draft_for(context.scene)
        return _job is None and draft is not None and draft.collection is not None and context.window is not None

    def execute(self,context):
        global _job
        from . import decorators as editor
        try:
            if not self.poll(context):raise ValueError('Wait for the current geometry preview import.')
            draft=editor.draft_for(context.scene);catalog=editor.decode(draft.layout)
            controls={ob[editor.ROW]:ob for ob in editor.objects(draft)}
            if self.action=='CLEAR_ALL':
                clear_draft(draft);draft.preview_status='Geometry preview hidden';return {'FINISHED'}
            active=editor.active_row(context,catalog)
            selected=tuple(catalog.sets) if self.all_sets else ((active,) if active else ())
            if not selected:raise ValueError('Choose a decorator set first.')
            targets=tuple((controls[row.uid],row.path) for row in selected)
            if any(ob.library or ob.override_library or ob.type!='POINTCLOUD' for ob,_ in targets):
                raise ValueError('Use local decorator point clouds for Geometry Preview.')
            if self.action=='TOGGLE' and all(preview(ob) for ob,_ in targets):
                for ob,_ in targets:detach(ob)
                cleanup();draft.preview_status='Geometry preview hidden';return {'FINISHED'}
            self.scene=context.scene;self.source=(draft.source,draft.tags_root,draft.layout_stamp,draft.collection)
            self.targets=targets;self.paths=iter(dict.fromkeys(path for _,path in targets))
            self.groups={};self.warnings=[];self.stopped=False
            self.manager=context.window_manager;self.timer=self.manager.event_timer_add(.05,window=context.window)
            self.manager.modal_handler_add(self);_job=self
            draft.preview_status='Loading decorator preview models…'
            self.manager.progress_begin(0,len(set(path for _,path in targets)))
            return {'RUNNING_MODAL'}
        except Exception as exc:
            if _job is self:self.finish()
            self.report({'ERROR'},str(exc));return {'CANCELLED'}

    def modal(self,context,event):
        from . import decorators as editor
        if self.stopped:return {'CANCELLED'}
        if event.type=='ESC' and event.value=='PRESS':
            self.cancel(context);return {'CANCELLED'}
        if event.type!='TIMER':return {'RUNNING_MODAL'}
        try:
            draft=editor.draft_for(self.scene)
            if context.scene!=self.scene or self.source!=(draft.source,draft.tags_root,draft.layout_stamp,draft.collection):
                raise ValueError('The decorator scene changed; start Geometry Preview again.')
            path=next(self.paths,None)
            if path is not None:
                group,warning=prepare(draft.tags_root,path);self.groups[path]=group
                if warning:self.warnings.append(warning)
                self.manager.progress_update(len(self.groups));return {'RUNNING_MODAL'}
            for ob,path in self.targets:
                if bpy.data.objects.get(ob.name)!=ob:raise ValueError('A decorator set was removed while loading geometry.')
                group=self.groups[path];signature=json.loads(group['signature'])
                if model.stamp(draft.tags_root,[p for p,_,_ in signature])!=tuple(tuple(row) for row in signature):
                    raise ValueError('Decorator dependencies changed while loading. Refresh Geometry Preview.')
            previous=[(ob,preview(ob),preview(ob).node_group if preview(ob) else None,
                       preview(ob).show_in_editmode if preview(ob) else False,
                       preview(ob).show_viewport if preview(ob) else False,
                       unit_input(preview(ob)).value if preview(ob) and unit_input(preview(ob)) is not None else None) for ob,_ in self.targets]
            try:
                for ob,path in self.targets:attach(ob,self.groups[path],scene=self.scene)
            except BaseException:
                for ob,modifier,old,show,visible,units in previous:
                    if modifier:
                        modifier.node_group=old;modifier.show_in_editmode=show;modifier.show_viewport=visible
                        if units is not None:unit_input(modifier).value=units
                    else:detach(ob)
                raise
            draft.preview_status=f'Geometry preview · {len(self.targets)} sets'
            if self.warnings:draft.preview_status+=' · texture fallback'
            self.finish()
            if self.warnings:self.report({'WARNING'},self.warnings[0])
            return {'FINISHED'}
        except Exception as exc:
            try:editor.draft_for(self.scene).preview_status='Could not load geometry preview'
            except (AttributeError,ReferenceError):pass
            self.finish();self.report({'ERROR'},str(exc));return {'CANCELLED'}

    def finish(self):
        global _job
        if self.stopped:return
        self.stopped=True
        try:self.manager.event_timer_remove(self.timer)
        except (ReferenceError,RuntimeError):pass
        try:self.manager.progress_end()
        except (ReferenceError,RuntimeError):pass
        if _job is self:_job=None
        cleanup()

    def cancel(self,context):
        from . import decorators as editor
        editor.draft_for(self.scene).preview_status='Geometry preview cancelled'
        self.finish()


class NWO_MT_DecoratorGeometry(bpy.types.Menu):
    bl_label='Decorator Geometry Preview'
    def draw(self,context):
        op=self.layout.operator('nwo.decorator_geometry_preview',text='Show Geometry for All Sets');op.all_sets=True;op.action='REFRESH'
        self.layout.operator('nwo.decorator_geometry_preview',text='Hide All Geometry').action='CLEAR_ALL'


def draw(layout,context,draft):
    from . import decorators as editor
    uid=context.object.get(editor.ROW) if context.object else None
    if uid is None and draft.sets and 0<=draft.set_index<len(draft.sets):uid=draft.sets[draft.set_index].uid
    ob=next((ob for ob in editor.objects(draft) if ob.get(editor.ROW)==uid),None)
    row=layout.row(align=True);row.enabled=_job is None
    row.operator('nwo.decorator_geometry_preview',text='Geometry Preview',icon='CHECKBOX_HLT' if ob and preview(ob) else 'CHECKBOX_DEHLT')
    row.operator('nwo.decorator_geometry_preview',text='',icon='FILE_REFRESH').action='REFRESH'
    row.menu('NWO_MT_DecoratorGeometry',text='',icon='DOWNARROW_HLT')
    if _job:layout.label(text='Loading preview models… · Esc to cancel',icon='TIME')
    elif ob and preview(ob) and context.scene==live_scene():layout.label(text='Preview paused during Live View')
    elif draft.preview_status:layout.label(text=draft.preview_status)


@persistent
def clear_job(*args):
    if _job:
        try:_job.cancel(bpy.context)
        except ReferenceError:_job.finish()


classes=(NWO_OT_DecoratorGeometry,NWO_MT_DecoratorGeometry)


def register():
    for cls in classes:bpy.utils.register_class(cls)
    for handlers in (bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre,bpy.app.handlers.load_pre):handlers.append(clear_job)
    for handlers in (bpy.app.handlers.undo_post,bpy.app.handlers.redo_post,bpy.app.handlers.load_post):handlers.append(sync_visibility)
    # Blender restricts access to scene data during add-on registration.
    bpy.app.timers.register(sync_visibility)


def unregister():
    if bpy.app.timers.is_registered(sync_visibility):
        bpy.app.timers.unregister(sync_visibility)
    clear_job()
    for handlers in (bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre,bpy.app.handlers.load_pre):
        if clear_job in handlers:handlers.remove(clear_job)
    for handlers in (bpy.app.handlers.undo_post,bpy.app.handlers.redo_post,bpy.app.handlers.load_post):
        if sync_visibility in handlers:handlers.remove(sync_visibility)
    for scene in bpy.data.scenes:visibility(scene,False)
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
