"""Blender-authoritative flags, cameras and comments in Mission Editing."""
from dataclasses import replace
from functools import lru_cache
from math import radians, remainder, tau
from pathlib import Path
import re
from uuid import uuid4

import bpy
from mathutils import Euler, Vector

from ...coordinate_system import CoordinateSystem
from ... import import_transform
from ...game.sapien_edit_status import Phase
from ...tags import scenario_mission as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.camera_track import camera_correction_matrix
from ...tags.scenario_markers import enum_options
from . import workspaces, navigation_edit

COLLECTION='foundry_mission_markers'
ROW='foundry_mission_marker'
_saved={}


def draft_for(scene):return getattr(scene,'nwo_mission_draft',None)


@lru_cache(maxsize=8)
def decode(text):return tags.decode(text)


def baseline(draft):return tags.Catalog(draft.revision,decode(draft.baseline))


def marker_objects(collection):
    # Blender can retain a stale Collection.all_objects cache after undoing an
    # empty's deletion. Direct child links and scene.objects are already correct.
    pending=[collection];seen_collections=set();seen_objects=set()
    while pending:
        child=pending.pop()
        if child.session_uid in seen_collections:continue
        seen_collections.add(child.session_uid);pending.extend(child.children)
        for ob in child.objects:
            if ob.session_uid not in seen_objects:
                seen_objects.add(ob.session_uid);yield ob


def changed(self=None,context=None,*,scene=None):
    from ..game_view_sapien_mission import changed as notify
    notify(self,context,scene=scene)


def matrix(row,scene):
    cs=CoordinateSystem.from_scene(scene.nwo);axes=import_transform.rotation_matrix(scene.nwo).to_3x3()
    yaw,pitch,roll=row.rotation;rot=Euler((roll,-pitch,yaw),'ZYX').to_matrix()
    basis=axes@rot@(camera_correction_matrix if row.kind=='CAMERA' else axes.transposed())
    result=basis.to_4x4();result.translation=(axes@Vector(row.position))*(1/cs.to_world_scale)
    return result


def sample(ob,row,scene):
    if ob.library or ob.override_library or ob.parent or ob.constraints or ob.animation_data or len(ob.users_collection)!=1:
        raise ValueError(f'{ob.name}: use a local unparented mission marker.')
    if ob.type!=('CAMERA' if row.kind=='CAMERA' else 'EMPTY'):raise ValueError('Mission marker object type changed. Undo or reload.')
    if row.kind=='CAMERA' and (ob.data.type!='PERSP' or ob.data.animation_data or ob.data.shift_x or ob.data.shift_y):
        raise ValueError('Mission camera points use unanimated perspective cameras without lens shift.')
    basis=ob.matrix_world.to_3x3()
    if basis.determinant()<=0 or any(abs(c.length-1)>1e-4 for c in basis.col) or any(abs(basis.col[i].dot(basis.col[j]))>1e-4 for i,j in ((0,1),(0,2),(1,2))):
        raise ValueError('Mission markers require unit scale without shear.')
    cs=CoordinateSystem.from_scene(scene.nwo);axes=import_transform.rotation_matrix(scene.nwo).to_3x3()
    rot=axes.transposed()@basis@(camera_correction_matrix.transposed() if row.kind=='CAMERA' else axes)
    angles=rot.to_euler('ZYX',Euler((row.rotation[2],-row.rotation[1],row.rotation[0]),'ZYX'))
    rotation=(angles.z,-angles.y,angles.x);pos=tuple((axes.transposed()@ob.matrix_world.translation)*cs.to_world_scale)
    if navigation_edit.same_position(pos,row.position):pos=row.position
    if all(abs(remainder(a-b,tau))<1e-5 for a,b in zip(rotation,row.rotation)):rotation=row.rotation
    if row.kind=='FLAG':
        if abs(rotation[2])>1e-4:raise ValueError('Cutscene flags support facing and elevation, without roll.')
        rotation=(*rotation[:2],0.)
    return replace(row,position=tuple(tags.f32(v) for v in pos),rotation=tuple(tags.f32(v) for v in rotation),
                   comment=ob.nwo_mission.comment if row.kind=='COMMENT' else row.comment,
                   comment_type=int(ob.nwo_mission.comment_type) if row.kind=='COMMENT' else row.comment_type,
                   camera_type=int(ob.nwo_mission.camera_type) if row.kind=='CAMERA' else row.camera_type,
                   flags=(row.flags&~1)|int(ob.nwo_mission.relative) if row.kind=='CAMERA' else row.flags)


def collect(context,draft,*,include_unchanged=False):
    if not draft or not draft.collection:return None
    if context.scene.library or draft.collection.users!=2:raise ValueError('Use a local scene with its own mission-marker collection.')
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale,cs.forward)!=(draft.scale,draft.forward):raise ValueError('Restore the scene units and forward axis used to load mission markers.')
    context.view_layer.update();rows=decode(draft.layout);objects={}
    for ob in marker_objects(draft.collection):
        uid=ob.get(ROW)
        if uid is None:continue
        if uid in objects:raise ValueError('Use Duplicate in the Mission inspector, or undo the object duplication.')
        objects[uid]=ob
    if objects.keys()!={r.uid for r in rows}:raise ValueError('Use Delete in the Mission inspector, or undo the object deletion.')
    old={r.uid:r for r in decode(draft.baseline)}
    result=tuple(sample(objects[r.uid],replace(r,position=old[r.uid].position,rotation=old[r.uid].rotation) if r.uid in old else r,context.scene) for r in rows)
    edit=tags.Edit(draft.revision,decode(draft.baseline),result);tags.validate(edit,baseline(draft))
    return edit if include_unchanged or edit.before!=edit.after else None


def edit_for(context,path,root):
    draft=draft_for(context.scene)
    if not draft or not draft.collection or (draft.source,draft.tags_root)!=(str(path),str(root)):return None
    # Layout retains identities/order; object properties own the current pose
    # and text, even when they equal a newly saved baseline.
    result=collect(context,draft,include_unchanged=True);before=_saved.get(draft.source) or baseline(draft)
    after=result.after if result else decode(draft.layout)
    return tags.Edit(before.revision,before.rows,after) if after!=before.rows else None


def live_edit(context,draft):
    result=edit_for(context,draft.source,draft.tags_root);before=_saved.get(draft.source) or baseline(draft)
    return result or tags.Edit(before.revision,before.rows,before.rows)


def accept_saved(scene,saved):
    if saved is None:return lambda:None
    draft=draft_for(scene);previous=(draft.revision,draft.baseline);old=_saved.get(draft.source)
    _saved[draft.source]=saved.catalog;draft.revision=saved.catalog.revision;draft.baseline=tags.encode(saved.catalog.rows)
    # Undo may already have restored exactly this RNA baseline. The saved
    # namespace still changed, so the live sampler must acknowledge it again.
    changed(scene=scene)
    def rollback():
        draft.revision,draft.baseline=previous
        if old is None:_saved.pop(draft.source,None)
        else:_saved[draft.source]=old
        changed(scene=scene)
    return rollback


def clear_editor(draft):
    from . import mission_preview
    mission_preview.stop()
    parent=draft.collection;draft.collection=None
    if parent:
        for ob in tuple(marker_objects(parent)):
            if ROW in ob and len(ob.users_collection)==1 and not ob.library:
                data=ob.data;bpy.data.objects.remove(ob,do_unlink=True)
                if data and not data.users:bpy.data.cameras.remove(data)
        for child in reversed(tuple(parent.children_recursive)):
            if child.get(COLLECTION) and not child.objects and not child.children and child.users==1:bpy.data.collections.remove(child)
        if not parent.objects and not parent.children and parent.users==1:bpy.data.collections.remove(parent)
    draft.source=draft.tags_root=draft.revision='';draft.baseline=draft.layout='[]'


def protects(context,path,root,reload=False):
    draft=draft_for(context.scene)
    if not draft or not draft.collection or (not reload and (draft.source,draft.tags_root)==(str(path),str(root))):return False
    try:return bool(edit_for(context,draft.source,draft.tags_root))
    except (ValueError,RuntimeError):return True


def reset(context,path,root,reload=False):
    draft=draft_for(context.scene)
    if draft and draft.collection and (reload or (draft.source,draft.tags_root)!=(str(path),str(root))):clear_editor(draft)


def load(context,path,root):
    cat=tags.read(path,root);draft=draft_for(context.scene)
    if draft.collection:clear_editor(draft)
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    draft.source,draft.tags_root=str(path),str(root);draft.scale,draft.forward=cs.scale,cs.forward
    draft.revision=cat.revision;draft.baseline=draft.layout=tags.encode(cat.rows);_saved.pop(draft.source,None)
    parent=bpy.data.collections.new(f'Mission — {path.stem}');parent[COLLECTION]=str(path)
    context.scene.collection.children.link(parent);draft.collection=parent
    for kind,label in (('FLAG','Cutscene Flags'),('CAMERA','Camera Points'),('COMMENT','Comments')):
        child=bpy.data.collections.new(label);child[COLLECTION]=str(path);child['mission_kind']=kind;parent.children.link(child)
        for row in tags.of_kind(cat.rows,kind):make_object(context,child,row)
    context.view_layer.update();workspaces._visibility.clear();changed(context=context)


def make_object(context,collection,row):
    data=bpy.data.cameras.new(row.name) if row.kind=='CAMERA' else None
    if data:
        data.type='PERSP';data.sensor_fit='HORIZONTAL';data.angle=radians(78)
        data.display_size=CoordinateSystem.from_scene(context.scene.nwo).distance(.2,world_units=True)
    ob=bpy.data.objects.new(row.name,data);collection.objects.link(ob);ob[ROW]=row.uid
    ob.nwo.export_this=False;ob.hide_render=True;ob.lock_scale=(True,True,True);ob.rotation_mode='ZYX'
    if row.kind=='FLAG':
        ob.empty_display_type='ARROWS';ob.empty_display_size=CoordinateSystem.from_scene(context.scene.nwo).distance(.2,world_units=True)
        forward=CoordinateSystem.from_scene(context.scene.nwo).forward;ob.lock_rotation=(forward.startswith('x'),forward.startswith('y'),False)
    elif row.kind=='COMMENT':
        ob.empty_display_type='SPHERE';ob.empty_display_size=CoordinateSystem.from_scene(context.scene.nwo).distance(.15,world_units=True)
        ob.lock_rotation=(True,True,True);ob.show_name=True
    ob.matrix_world=matrix(row,context.scene);ob.nwo_mission.camera_type=str(row.camera_type);ob.nwo_mission.relative=bool(row.flags&1)
    ob.nwo_mission.comment=row.comment;ob.nwo_mission.comment_type=str(row.comment_type)
    return ob


def selected(context):
    draft=draft_for(context.scene);ob=context.object
    if not draft or not draft.collection or not ob or not any(item==ob for item in marker_objects(draft.collection)):return None
    return next((r for r in decode(draft.layout) if r.uid==ob.get(ROW)),None)


def commit(context,rows,active_uid):
    draft=draft_for(context.scene);before=_saved.get(draft.source) or baseline(draft)
    with read_only_tags(),ScenarioDocument(draft.source,tags_root=draft.tags_root,game='reach',must_exist=True) as doc:
        tags.stage(doc,tags.Edit(before.revision,before.rows,rows))
    if any(c.users!=1 or c.library or c.override_library for c in draft.collection.children if c.get(COLLECTION)):
        raise ValueError('Mission collections must belong only to this scene.')
    from . import mission_preview
    mission_preview.stop()
    objects={o[ROW]:o for o in marker_objects(draft.collection) if ROW in o};keep={r.uid for r in rows}
    for uid,ob in objects.items():
        if uid not in keep:
            data=ob.data;bpy.data.objects.remove(ob,do_unlink=True)
            if data and not data.users:bpy.data.cameras.remove(data)
    for row in rows:
        ob=objects.get(row.uid)
        if ob is None:
            owner=next(c for c in draft.collection.children if c.get('mission_kind')==row.kind)
            ob=make_object(context,owner,row)
        ob.name=row.name
        if row.uid==active_uid:
            for old in context.selected_objects:old.select_set(False)
            ob.select_set(True);context.view_layer.objects.active=ob
    draft.layout=tags.encode(rows)
    context.view_layer.update()
    workspaces._visibility.clear();changed(context=context)


class NWO_MissionDraft(bpy.types.PropertyGroup):
    source:bpy.props.StringProperty()
    tags_root:bpy.props.StringProperty()
    revision:bpy.props.StringProperty()
    baseline:bpy.props.StringProperty(default='[]')
    layout:bpy.props.StringProperty(default='[]')
    scale:bpy.props.StringProperty()
    forward:bpy.props.StringProperty()
    collection:bpy.props.PointerProperty(type=bpy.types.Collection)


class NWO_MissionObject(bpy.types.PropertyGroup):
    camera_type:bpy.props.EnumProperty(name='Camera Type',items=tuple((str(i),n.title(),'') for i,n in enumerate(enum_options('reach','cutscene camera points','type'))),update=changed)
    relative:bpy.props.BoolProperty(name='Edit as Relative',update=changed)
    comment:bpy.props.StringProperty(name='Text',maxlen=255,update=changed)
    comment_type:bpy.props.EnumProperty(name='Type',items=tuple((str(i),n.title(),'') for i,n in enumerate(enum_options('reach','comments','type'))),update=changed)


class NWO_OT_MissionMarker(bpy.types.Operator):
    bl_idname='nwo.mission_marker'
    bl_label='Edit Mission Marker'
    bl_options={'REGISTER','UNDO'}
    action:bpy.props.EnumProperty(items=tuple((v,v.title(),'') for v in ('CREATE','DUPLICATE','RENAME','DELETE')))
    kind:bpy.props.EnumProperty(items=(('FLAG','Cutscene Flag',''),('CAMERA','Camera Point',''),('COMMENT','Comment','')))
    name:bpy.props.StringProperty(name='Name',maxlen=31)
    uid:bpy.props.StringProperty(options={'HIDDEN'})
    capture:bpy.props.BoolProperty(default=False,options={'HIDDEN'})

    @classmethod
    def poll(cls,context):
        return context.mode=='OBJECT' and workspaces.mode(context.workspace)=='MISSION' and bool(draft_for(context.scene).collection)

    def invoke(self,context,event):
        from .script_points import unique_name
        row=selected(context);draft=draft_for(context.scene)
        if self.action!='CREATE':
            if row is None:return {'CANCELLED'}
            self.uid=row.uid;self.kind=row.kind
        if self.action=='DELETE':
            return context.window_manager.invoke_confirm(self,event,title='Delete Mission Marker?',message='Referenced markers cannot be deleted. Surviving references will be preserved.',confirm_text='Delete')
        suggested={'CAMERA':'camera','FLAG':'flag','COMMENT':'comment'}[self.kind]
        if self.action=='DUPLICATE':
            stem=re.sub(r'[^A-Za-z0-9_]', '_', row.name)
            if not stem or stem[0].isdigit():stem=suggested+'_'+stem
            suggested=stem+'_copy'
        self.name=(row.name if self.action=='RENAME' else unique_name(suggested,
                    (r.name for r in decode(draft.layout) if r.kind==self.kind)))
        return context.window_manager.invoke_props_dialog(self,title=self.action.title()+' '+{'CAMERA':'Camera Point','FLAG':'Cutscene Flag','COMMENT':'Comment'}[self.kind])

    def draw(self,context):
        self.layout.prop(self,'name')
        if self.action=='RENAME' and self.kind!='COMMENT':self.layout.label(text='Save Scenario Tag updates script references.',icon='INFO')

    def execute(self,context):
        from .script_points import unique_name
        from . import mission_preview
        draft=draft_for(context.scene)
        try:
            current=collect(context,draft,include_unchanged=True);rows=list(current.after)
            old=next((r for r in rows if r.uid==(self.uid or (selected(context).uid if selected(context) else ''))),None)
            if self.action!='CREATE' and old is None:raise ValueError('Select a mission marker.')
            captured=mission_preview.view_state(context) if self.capture and self.action=='CREATE' and self.kind=='CAMERA' else None
            preview_fov=None
            if self.action=='DUPLICATE' and old.kind=='CAMERA':
                source=next(o for o in marker_objects(draft.collection) if o.get(ROW)==old.uid)
                preview_fov=source.data.angle
            if self.action=='DELETE':rows.remove(old);uid=''
            elif self.action=='RENAME':
                if self.name!=old.name and old.kind!='COMMENT':tags.valid_name(self.name)
                uid=old.uid;rows[rows.index(old)]=replace(old,name=self.name)
            else:
                kind=old.kind if self.action=='DUPLICATE' else self.kind
                name=self.name or unique_name({'CAMERA':'camera','FLAG':'flag','COMMENT':'comment'}[kind],(r.name for r in rows if r.kind==kind))
                uid=uuid4().hex
                if self.action=='DUPLICATE':new=replace(old,uid=uid,name=name)
                else:
                    cs=CoordinateSystem.from_scene(context.scene.nwo);axes=import_transform.rotation_matrix(context.scene.nwo).to_3x3()
                    position=tuple(tags.f32(v) for v in (axes.transposed()@context.scene.cursor.location)*cs.to_world_scale)
                    new=tags.Row(uid,kind,name,position,(0.,0.,0.))
                rows.append(new)
                # Keep per-block ordering canonical across file saves.
                rows=[r for k in tags.BLOCKS for r in rows if r.kind==k]
            commit(context,tuple(rows),uid)
            if captured is not None:mission_preview.capture(context,context.view_layer.objects.active,captured)
            if preview_fov is not None:context.view_layer.objects.active.data.angle=preview_fov
        except (OSError,ValueError,RuntimeError) as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_RetryMissionMarkerSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_mission_marker_sync'
    bl_label = 'Retry Mission Marker Sync'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        result = controller.readiness.features.get('mission') if controller else None
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT} and controller.future is None)

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).mission.restore()
        return {'FINISHED'}


def draw_actions(layout,context):
    layout.operator_context='INVOKE_DEFAULT'
    op=layout.operator('nwo.edit_player_definition',text='Add Player Start',icon='USER');op.kind='START';op.action='CREATE'
    row=layout.row(align=True)
    for kind,label,icon in (('FLAG','Add Flag','EMPTY_AXIS'),('CAMERA','Add Camera','CAMERA_DATA')):
        op=row.operator('nwo.mission_marker',text=label,icon=icon);op.action='CREATE';op.kind=kind
    op=layout.operator('nwo.mission_marker',text='New Camera from View',icon='VIEW_CAMERA');op.action='CREATE';op.kind='CAMERA';op.capture=True
    op=layout.operator('nwo.mission_marker',text='Add Comment',icon='TEXT');op.action='CREATE';op.kind='COMMENT'
    if NWO_OT_RetryMissionMarkerSync.poll(context):
        layout.operator('nwo.retry_mission_marker_sync', icon='FILE_REFRESH')
    layout.label(text='Select markers in the Outliner.')


def draw_inspector(layout,context):
    from . import mission_preview
    row=selected(context)
    if mission_preview.active():layout.operator('nwo.mission_preview',text='Return to Editor',icon='LOOP_BACK').action='RETURN'
    if row is None:layout.label(text='Select a mission marker.');return
    ob=context.object;layout.label(text=row.name,icon={'CAMERA':'CAMERA_DATA','FLAG':'EMPTY_AXIS','COMMENT':'TEXT'}[row.kind])
    buttons=layout.row(align=True);buttons.operator_context='INVOKE_DEFAULT'
    for action,label,icon in (('DUPLICATE','Duplicate','DUPLICATE'),('RENAME','Rename','GREASEPENCIL'),('DELETE','Delete','TRASH')):
        op=buttons.operator('nwo.mission_marker',text=label,icon=icon);op.action=action;op.uid=row.uid
    layout.prop(ob,'location')
    if row.kind=='COMMENT':
        layout.prop(ob.nwo_mission,'comment_type');layout.prop(ob.nwo_mission,'comment')
    else:layout.prop(ob,'rotation_euler')
    if row.kind=='CAMERA':
        layout.prop(ob.nwo_mission,'camera_type');layout.prop(ob.nwo_mission,'relative')
        layout.prop(ob.data,'angle',text='Preview FOV')
        layout.label(text='Reach camera points do not store FOV.',icon='INFO')
        buttons=layout.row(align=True)
        reason=mission_preview.unavailable(ob)
        preview_button=buttons.row(align=True);preview_button.enabled=not reason
        preview_button.operator('nwo.mission_preview',text='Preview Camera',icon='VIEW_CAMERA').action='PREVIEW'
        buttons.operator('nwo.mission_preview',text='Update from View',icon='EYEDROPPER').action='CAPTURE'
        if reason:layout.label(text=reason,icon='INFO')
    layout.label(text='Save Scenario Tag commits mission markers.')


class NWO_PT_MissionInspector(bpy.types.Panel):
    bl_label='Mission Marker';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category=workspaces.INSPECTOR_TAB
    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='MISSION'
    def draw(self,context):draw_inspector(self.layout,context)


class NWO_PT_MissionObject(bpy.types.Panel):
    bl_label='Halo Mission Marker';bl_space_type='PROPERTIES';bl_region_type='WINDOW';bl_context='object'
    @classmethod
    def poll(cls,context):return selected(context) is not None
    def draw(self,context):draw_inspector(self.layout,context)


class NWO_PT_MissionScriptPoints(bpy.types.Panel):
    bl_label='Script Points';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category=workspaces.INSPECTOR_TAB;bl_options={'DEFAULT_CLOSED'}
    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='MISSION'
    def draw(self,context):
        from . import script_points
        script_points.draw(self.layout,context)


classes=(NWO_MissionDraft,NWO_MissionObject,NWO_OT_MissionMarker,NWO_OT_RetryMissionMarkerSync,
         NWO_PT_MissionInspector,NWO_PT_MissionObject,NWO_PT_MissionScriptPoints)


def register():
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_mission_draft=bpy.props.PointerProperty(type=NWO_MissionDraft)
    bpy.types.Object.nwo_mission=bpy.props.PointerProperty(type=NWO_MissionObject)
    from . import mission_preview, mission_text, named_locations, performances, scavenger, script_sources, spawn_settings, titles
    mission_preview.register()
    scavenger.register()
    titles.register()
    mission_text.register()
    named_locations.register()
    spawn_settings.register()
    performances.register()
    script_sources.register()


def unregister():
    from . import mission_preview, mission_text, named_locations, performances, scavenger, script_sources, spawn_settings, titles
    script_sources.unregister()
    performances.unregister()
    spawn_settings.unregister()
    named_locations.unregister()
    mission_text.unregister()
    titles.unregister()
    scavenger.unregister()
    mission_preview.unregister()
    del bpy.types.Object.nwo_mission;del bpy.types.Scene.nwo_mission_draft
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
    _saved.clear();decode.cache_clear()
