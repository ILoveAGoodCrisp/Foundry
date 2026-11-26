"""Curve and volume authoring in Halo AI Navigation."""
from dataclasses import replace
from functools import lru_cache
from math import cos, sin, pi
from pathlib import Path
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_air_hints as tags
from . import workspaces

ROW = 'foundry_air_hint'
COLLECTION = 'foundry_ai_air_hints'
_saved = {}
_loading = False
_draw = None
_volume_cache = (None, None, None)


def draft_for(scene): return getattr(scene, 'nwo_air_hint_draft', None)
@lru_cache(maxsize=8)
def decode(text): return tags.decode(text)
def key(scene, d): return scene.session_uid, d.source


def changed(self=None, context=None):
    if _loading: return
    from ..game_view_sapien_air_hints import changed as notify
    notify(self, context)
    if context and context.screen:
        for a in context.screen.areas: a.tag_redraw()


def selected(context, d):
    ob = context.active_object
    return ob if ob and d.collection and ob.name in d.collection.objects and ROW in ob else None


def world(cs, p): return tuple((axis_rotation(cs.to_halo_rotation).to_3x3() @ Vector(p))*cs.to_world_scale)


def snapshot(context, d):
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (d.scale, d.forward): raise ValueError('Restore the units and forward axis used to load hints.')
    base = decode(d.baseline); rows = []
    if context.scene.library or context.scene.override_library: raise ValueError('Use a local scene for navigation editing.')
    for ob in d.collection.objects if d.collection else ():
        if ROW not in ob: continue
        if ob.library or ob.override_library or ob.parent or ob.constraints or ob.animation_data or ob.modifiers:
            raise ValueError('Use local hints without parents, modifiers, constraints or animation.')
        h = ob.nwo_air_hint; uid = ob[ROW]
        old = next((r for r in base.rows if r.uid == uid), None)
        if h.kind == 'AVOIDANCE':
            if ob.type != 'EMPTY' or min(ob.scale) <= 0 or max(ob.scale)-min(ob.scale) > 1e-5: raise ValueError('Avoidance volumes support positive uniform scale only.')
            direction = axis_rotation(cs.to_halo_rotation).to_3x3() @ (ob.matrix_world.to_quaternion() @ Vector((0,0,1)))
            row = tags.Hint(uid, h.kind, (world(cs, ob.matrix_world.translation),), h.bsp,
                shape=h.shape, radius=h.radius*ob.scale.x, height=h.height*ob.scale.x, direction=tuple(direction))
            if old and h.shape == 'sphere': row = replace(row, height=old.height, direction=old.direction)
        else:
            if ob.type != 'CURVE' or ob.data.users != 1 or len(ob.data.splines) != 1 or ob.data.shape_keys: raise ValueError('Use one unshared curve per flight route.')
            if ob.mode == 'EDIT': ob.update_from_editmode()
            spline = ob.data.splines[0]
            if spline.use_cyclic_u: raise ValueError('Flying AI routes must have open ends.')
            if h.kind == 'FLIGHT':
                if spline.type != 'POLY': raise ValueError('Flight hints use a poly curve.')
                points = tuple(world(cs, ob.matrix_world @ Vector(p.co[:3])) for p in spline.points)
                row = tags.Hint(uid, h.kind, points, bsp=-1, areas=tuple(sorted((a.zone, a.area) for a in h.areas)))
            else:
                if spline.type != 'BEZIER': raise ValueError('Spline hints use a Bezier curve.')
                points = tuple(world(cs, ob.matrix_world @ p.co) for p in spline.bezier_points)
                tangents = []; flags = []
                for p in spline.bezier_points:
                    right, left = p.handle_right-p.co, p.co-p.handle_left
                    if (right-left).length*cs.to_world_scale > 2e-4: raise ValueError('Keep spline handles mirrored: Reach stores one tangent per control point.')
                    tangents.append(world(cs, ob.matrix_world.to_3x3() @ (right*.6))) # Hermite derivative = tangent * 5.
                    flags.append(p.radius < .5)
                row = tags.Hint(uid, h.kind, points, h.bsp, h.spline_name, radius=h.radius,
                               interval=h.interval, tangents=tuple(tangents), flags=tuple(flags))
        if old:
            # Avoid synthetic edits from matrix and float round trips.
            updates = {}
            for name in ('points', 'tangents'):
                a, b = getattr(row, name), getattr(old, name)
                if len(a)==len(b) and all(abs(x-y)<max(1e-4,abs(y)*2e-7) for p,q in zip(a,b) for x,y in zip(p,q)): updates[name]=b
            if all(abs(x-y)<1e-5 for x,y in zip(row.direction,old.direction)): updates['direction']=old.direction
            row = replace(row, **updates)
        rows.append(row)
    # Collection order is not an authored index. Retain baseline slots and
    # append new identities deterministically, including after native undo.
    order = {r.uid:i for i,r in enumerate(base.rows)}
    return replace(base, rows=tuple(sorted(rows, key=lambda r:(tuple(tags.BLOCKS).index(r.kind), order.get(r.uid,65536), r.uid))))


def live_edit(context, d):
    context.view_layer.update()
    before = _saved.get(key(context.scene,d), decode(d.baseline)); after = snapshot(context,d)
    edit = tags.Edit(before,after); tags.validate(edit,before); return edit


def edit_for(context,path,root):
    d=draft_for(context.scene)
    if not d or not d.baseline or (d.source,d.tags_root)!=(str(path),str(root)): return None
    edit=live_edit(context,d)
    return edit if tags.values(edit.before)!=tags.values(edit.after) else None


def accept_saved(scene,result):
    if result is None: return lambda:None
    d=draft_for(scene); old=d.baseline; cached=_saved.get(key(scene,d))
    d.baseline=tags.encode(result.catalog); _saved[key(scene,d)]=result.catalog
    def rollback():
        d.baseline=old
        if cached is None: _saved.pop(key(scene,d),None)
        else: _saved[key(scene,d)]=cached
    return rollback


def make(context,d,h):
    if not d.collection:
        d.collection=bpy.data.collections.new('AI Flying Navigation')
        context.scene.collection.children.link(d.collection);d.collection[COLLECTION]=True
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    name=h.name or {'AVOIDANCE':'Avoidance Volume','FLIGHT':'Flight Route','SPLINE':'Spline Route'}[h.kind]
    if h.kind=='AVOIDANCE':
        ob=bpy.data.objects.new(name,None); ob.location=cs.position(h.points[0],world_units=True)
        direction=axis_rotation(cs.from_halo_rotation).to_3x3() @ Vector(h.direction)
        if direction.length>1e-5: ob.rotation_euler=Vector((0,0,1)).rotation_difference(direction).to_euler()
        ob.empty_display_type='SPHERE'; ob.empty_display_size=cs.distance(h.radius,world_units=True)
    else:
        curve=bpy.data.curves.new(name,'CURVE');curve.dimensions='3D';curve.resolution_u=24
        s=curve.splines.new('POLY' if h.kind=='FLIGHT' else 'BEZIER')
        points=s.points if h.kind=='FLIGHT' else s.bezier_points;points.add(len(h.points)-1)
        for i,(p,pos) in enumerate(zip(points,h.points)):
            co=cs.position(pos,world_units=True)
            if h.kind=='FLIGHT':p.co=(*co,1)
            else:
                p.co=co;p.handle_left_type=p.handle_right_type='FREE'
                tangent=cs.position(tuple(v*5/3 for v in h.tangents[i]),world_units=True)
                p.handle_left=co-tangent;p.handle_right=co+tangent;p.radius=0 if h.flags[i] else 1
        ob=bpy.data.objects.new(name,curve)
    d.collection.objects.link(ob);ob[ROW]=h.uid;ob.hide_render=True;ob.nwo.export_this=False
    props=ob.nwo_air_hint
    for k in ('kind','bsp','shape','radius','height','interval'):setattr(props,k,getattr(h,k))
    props.spline_name=h.name
    for zone,area in h.areas:r=props.areas.add();r.zone,r.area=zone,area
    return ob


def load(context,path,root,*,reload=False):
    global _loading
    d=draft_for(context.scene)
    if d.baseline and (d.source,d.tags_root)==(str(path),str(root)) and not reload:return
    if d.baseline and edit_for(context,d.source,d.tags_root):raise ValueError('Save hint edits before loading another scenario.')
    cat=tags.read(path,root);_loading=True
    try:
        if not d.collection:
            d.collection=bpy.data.collections.new('AI Flying Navigation');context.scene.collection.children.link(d.collection);d.collection[COLLECTION]=True
        for ob in tuple(d.collection.objects):bpy.data.objects.remove(ob,do_unlink=True)
        d.source,d.tags_root,d.baseline=str(path),str(root),tags.encode(cat)
        cs=CoordinateSystem.from_scene(context.scene.nwo);d.scale,d.forward=cs.scale,cs.forward
        for h in cat.rows:make(context,d,h)
        _saved[key(context.scene,d)]=cat
    finally:_loading=False
    changed(context=context);workspaces._visibility.clear()


def protects(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or (not reload and (d.source,d.tags_root)==(str(path),str(root))):return False
    try:return bool(edit_for(context,d.source,d.tags_root))
    except (ValueError,RuntimeError):return True


def reset(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or (not reload and (d.source,d.tags_root)==(str(path),str(root))):return
    _saved.pop(key(context.scene,d),None)
    if d.collection:
        for ob in tuple(d.collection.objects):bpy.data.objects.remove(ob,do_unlink=True)
    d.baseline=''


class NWO_AirHintArea(bpy.types.PropertyGroup):
    zone:bpy.props.StringProperty(update=changed)
    area:bpy.props.StringProperty(update=changed)


class NWO_AirHint(bpy.types.PropertyGroup):
    kind:bpy.props.StringProperty()
    bsp:bpy.props.IntProperty(name='BSP Index',default=0,min=-1,max=15,update=changed)
    shape:bpy.props.EnumProperty(name='Shape',items=(('sphere','Sphere',''),('pill','Capsule','')),update=changed)
    radius:bpy.props.FloatProperty(name='Radius (wu)',default=1,min=.001,update=changed)
    height:bpy.props.FloatProperty(name='Capsule Length (wu)',default=2,min=0,update=changed)
    interval:bpy.props.FloatProperty(name='Time Between Points',default=1,min=0,unit='TIME',update=changed)
    spline_name:bpy.props.StringProperty(name='Spline Name',update=changed)
    areas:bpy.props.CollectionProperty(type=NWO_AirHintArea)


class NWO_AirHintDraft(bpy.types.PropertyGroup):
    collection:bpy.props.PointerProperty(type=bpy.types.Collection)
    source:bpy.props.StringProperty()
    tags_root:bpy.props.StringProperty()
    baseline:bpy.props.StringProperty()
    scale:bpy.props.StringProperty()
    forward:bpy.props.StringProperty()


class NWO_OT_AirHintEdit(bpy.types.Operator):
    bl_idname='nwo.air_hint_edit';bl_label='Edit Flying AI Hint';bl_options={'REGISTER','UNDO'}
    action:bpy.props.StringProperty(default='ADD')
    kind:bpy.props.StringProperty(default='AVOIDANCE')
    area_index:bpy.props.IntProperty(default=-1)

    def execute(self,context):
        d=draft_for(context.scene);ob=selected(context,d)
        try:
            if not d.baseline:raise ValueError('Load Halo AI Navigation first.')
            if self.action in {'MIRROR','ATTACH','SUBDIVIDE'} and (not ob or ob.type!='CURVE'):
                raise ValueError('Select a route curve.')
            if self.action in {'MIRROR','ATTACH'} and ob.nwo_air_hint.kind!='SPLINE':
                raise ValueError('Select a spline hint.')
            if self.action=='AREA' and (not ob or ob.nwo_air_hint.kind!='FLIGHT'):
                raise ValueError('Select a flight hint.')
            if self.action in {'ADD','DUPLICATE','DELETE'} and context.object and context.object.mode!='OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            if self.action=='ADD':
                cs=CoordinateSystem.from_scene(context.scene.nwo);p=world(cs,context.scene.cursor.location)
                points=(p,) if self.kind=='AVOIDANCE' else (p,(p[0]+5,p[1],p[2]))
                h=tags.Hint(uuid4().hex,self.kind,points,bsp=-1 if self.kind=='FLIGHT' else 0,
                    tangents=((1.,0.,0.),)*len(points) if self.kind=='SPLINE' else (),flags=(False,)*len(points) if self.kind=='SPLINE' else ())
                ob=make(context,d,h)
            elif not ob:raise ValueError('Select a flying AI hint.')
            elif self.action=='DELETE':bpy.data.objects.remove(ob,do_unlink=True);ob=None
            elif self.action=='DUPLICATE':
                h=next(h for h in snapshot(context,d).rows if h.uid==ob[ROW]);ob=make(context,d,replace(h,uid=uuid4().hex,name=h.name+'_copy' if h.name else ''))
            elif self.action=='AREA':
                zone,area=decode(d.baseline).areas[self.area_index];rows=ob.nwo_air_hint.areas
                existing=next((i for i,r in enumerate(rows) if (r.zone,r.area)==(zone,area)),None)
                if existing is not None:rows.remove(existing)
                else:r=rows.add();r.zone,r.area=zone,area
            elif self.action=='MIRROR':
                mode=ob.mode
                if mode=='EDIT':bpy.ops.object.mode_set(mode='OBJECT')
                for p in ob.data.splines[0].bezier_points:
                    p.handle_left_type=p.handle_right_type='FREE';p.handle_left=2*p.co-p.handle_right
                if mode=='EDIT':bpy.ops.object.mode_set(mode='EDIT')
            elif self.action=='ATTACH':
                mode=ob.mode
                if mode=='EDIT':bpy.ops.object.mode_set(mode='OBJECT')
                for p in ob.data.splines[0].bezier_points:
                    if p.select_control_point:p.radius=1 if p.radius<.5 else 0
                if mode=='EDIT':bpy.ops.object.mode_set(mode='EDIT')
            elif self.action=='SUBDIVIDE':
                mode=ob.mode
                if mode!='EDIT':bpy.ops.object.mode_set(mode='EDIT');bpy.ops.curve.select_all(action='SELECT')
                bpy.ops.curve.subdivide()
                bpy.ops.object.mode_set(mode='OBJECT')
                if ob.nwo_air_hint.kind=='SPLINE':
                    for p in ob.data.splines[0].bezier_points:
                        p.handle_left_type=p.handle_right_type='FREE';p.handle_left=2*p.co-p.handle_right
                if mode=='EDIT':bpy.ops.object.mode_set(mode='EDIT')
            if ob:
                for o in context.selected_objects:o.select_set(False)
                ob.select_set(True);context.view_layer.objects.active=ob
            changed(context=context);return {'FINISHED'}
        except (ValueError,IndexError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}


class NWO_PT_AirHints(bpy.types.Panel):
    bl_label='Flying AI Navigation';bl_idname='NWO_PT_air_hints';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Navigation'
    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='AI'
    def draw(self,context):
        layout=self.layout;d=draft_for(context.scene)
        if not d or not d.baseline:layout.label(text='Load an AI Navigation scenario.');return
        layout.label(text='Live View is required to save route changes.',icon='INFO')
        row=layout.row(align=True)
        for kind,label in (('AVOIDANCE','Volume'),('FLIGHT','Flight'),('SPLINE','Spline')):
            op=row.operator('nwo.air_hint_edit',text=label,icon='ADD');op.kind=kind
        from .jump_hints import retryable
        if retryable(context,'air_hints'):
            layout.operator('nwo.retry_hint_sync', icon='FILE_REFRESH').feature = 'air_hints'
        ob=selected(context,d)
        if not ob:layout.label(text='Select a volume or route to edit.');return
        h=ob.nwo_air_hint;layout.prop(ob,'name')
        if h.kind!='FLIGHT':
            layout.prop(h,'bsp')
            bsps=decode(d.baseline).bsps
            if 0<=h.bsp<len(bsps):layout.label(text=bsps[h.bsp],icon='OUTLINER_COLLECTION')
            layout.prop(h,'radius')
        if h.kind=='AVOIDANCE':
            layout.prop(h,'shape')
            if h.shape=='pill':layout.prop(h,'height')
        elif h.kind=='SPLINE':
            layout.prop(h,'spline_name');layout.prop(h,'interval')
            layout.operator('nwo.air_hint_edit',text='Subdivide Route').action='SUBDIVIDE'
            layout.operator('nwo.air_hint_edit',text='Mirror Tangent Handles').action='MIRROR'
            layout.operator('nwo.air_hint_edit',text='Toggle Segment Attach / Detach').action='ATTACH'
            layout.label(text='Edit Mode: move or subdivide curve points.')
        else:
            layout.operator('nwo.air_hint_edit',text='Subdivide Route').action='SUBDIVIDE'
            layout.label(text='Assigned AI Areas')
            # Keep large area lists out of the main inspector.
            layout.menu('NWO_MT_air_hint_areas',text='Choose AI Areas')
            for area in h.areas:layout.label(text=f'{area.zone} / {area.area}')
        row=layout.row(align=True)
        for action in ('DUPLICATE','DELETE'):row.operator('nwo.air_hint_edit',text=action.title()).action=action


class NWO_MT_AirHintAreas(bpy.types.Menu):
    bl_label='Assign Flight Areas';bl_idname='NWO_MT_air_hint_areas'
    def draw(self,context):
        d=draft_for(context.scene);ob=selected(context,d);assigned={(a.zone,a.area) for a in ob.nwo_air_hint.areas} if ob else set()
        for i,(zone,area) in enumerate(decode(d.baseline).areas):
            op=self.layout.operator('nwo.air_hint_edit',text=f'{zone} / {area}',icon='CHECKBOX_HLT' if (zone,area) in assigned else 'CHECKBOX_DEHLT');op.action='AREA';op.area_index=i


def draw_volumes():
    global _volume_cache
    context=bpy.context;d=draft_for(context.scene)
    if not d or not d.collection or workspaces.mode(context.workspace)!='AI':return
    import gpu
    from gpu_extras.batch import batch_for_shader
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    objects=[ob for ob in d.collection.objects if ROW in ob and ob.nwo_air_hint.kind=='AVOIDANCE' and ob.visible_get()]
    signature=(cs,tuple((ob.session_uid,tuple(v for row in ob.matrix_world for v in row),ob.nwo_air_hint.shape,ob.nwo_air_hint.radius,ob.nwo_air_hint.height) for ob in objects))
    if signature==_volume_cache[0]:
        shader,batch=_volume_cache[1:]
        if batch:
            depth=gpu.state.depth_test_get()
            try:
                gpu.state.depth_test_set('LESS_EQUAL');shader.bind();shader.uniform_float('color',(.9,.35,.08,1));batch.draw(shader)
            finally:gpu.state.depth_test_set(depth)
        return
    points=[]
    for ob in objects:
        p=ob.nwo_air_hint;r=cs.distance(p.radius,world_units=True);length=cs.distance(p.height,world_units=True) if p.shape=='pill' else 0
        for axis in range(3):
            for end in ((0,length) if length else (0,)):
                ring=[]
                for i in range(49):
                    a=i*pi/24;v=[0.,0.,end];v[(axis+1)%3]+=r*cos(a);v[(axis+2)%3]+=r*sin(a);ring.append(ob.matrix_world@Vector(v))
                points.extend(p for pair in zip(ring,ring[1:]) for p in pair)
        if length:
            for x,y in ((r,0),(-r,0),(0,r),(0,-r)):points.extend((ob.matrix_world@Vector((x,y,0)),ob.matrix_world@Vector((x,y,length))))
    if not points:_volume_cache=(signature,None,None);return
    shader=gpu.shader.from_builtin('UNIFORM_COLOR');batch=batch_for_shader(shader,'LINES',{'pos':points})
    _volume_cache=(signature,shader,batch)
    depth=gpu.state.depth_test_get()
    try:
        gpu.state.depth_test_set('LESS_EQUAL');shader.bind();shader.uniform_float('color',(.9,.35,.08,1));batch.draw(shader)
    finally:gpu.state.depth_test_set(depth)


@persistent
def after_load(_):
    global _volume_cache
    _saved.clear();decode.cache_clear();_volume_cache=(None,None,None)


classes=(NWO_AirHintArea,NWO_AirHint,NWO_AirHintDraft,NWO_OT_AirHintEdit,NWO_MT_AirHintAreas,NWO_PT_AirHints)
def register():
    global _draw
    for c in classes:bpy.utils.register_class(c)
    bpy.types.Scene.nwo_air_hint_draft=bpy.props.PointerProperty(type=NWO_AirHintDraft)
    bpy.types.Object.nwo_air_hint=bpy.props.PointerProperty(type=NWO_AirHint)
    bpy.app.handlers.load_post.append(after_load)
    if not bpy.app.background:_draw=bpy.types.SpaceView3D.draw_handler_add(draw_volumes,(),'WINDOW','POST_VIEW')
def unregister():
    global _draw
    if _draw:bpy.types.SpaceView3D.draw_handler_remove(_draw,'WINDOW');_draw=None
    bpy.app.handlers.load_post.remove(after_load);after_load(None)
    del bpy.types.Scene.nwo_air_hint_draft;del bpy.types.Object.nwo_air_hint
    for c in reversed(classes):bpy.utils.unregister_class(c)
