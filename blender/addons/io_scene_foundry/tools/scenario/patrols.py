"""Undoable patrol inspector and waypoint handles in Halo AI Navigation."""
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector
from ...coordinate_system import CoordinateSystem, axis_rotation
from ...game.sapien_edit_status import Phase
from ...tags import scenario_patrols as tags
from . import workspaces

ROW = 'foundry_patrol_waypoint'
COLLECTION = 'foundry_ai_patrols'
_saved = {}
_loading = False
_draw = None
_centers = (None, {})
_overlay = None
_area_overlay = None


def token():return uuid4().hex
def draft_for(scene):return getattr(scene, 'nwo_patrol_draft', None)
@lru_cache(maxsize=8)
def decode(text):return tags.decode(text)
def selected(d):return d.rows[d.index] if 0 <= d.index < len(d.rows) else None
def transition(p):return p.transitions[p.transition_index] if p and 0 <= p.transition_index < len(p.transitions) else None
def key(scene,d):return scene.session_uid,d.source


def selected_waypoint(draft):
    route = transition(selected(draft)) if draft is not None else None
    if route and 0 <= route.waypoint_index < len(route.waypoints):
        waypoint = route.waypoints[route.waypoint_index]
        return waypoint if waypoint.object is not None else None


def working_frames(draft):
    if draft.frame_layout:
        from .script_points import decode_frames
        return decode_frames(draft.frame_layout)
    return decode(draft.baseline).frames


def changed(self=None, context=None):
    if _loading:return
    from ..game_view_sapien_patrols import changed as notify
    notify(self,context)
    if context and context.screen:
        for a in context.screen.areas:a.tag_redraw()


def world(context, position):
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    return tuple((axis_rotation(cs.to_halo_rotation).to_3x3() @ Vector(position))*cs.to_world_scale)


def snapshot(context,d):
    if context.scene.library or context.scene.override_library:raise ValueError('Use a local scene for patrol editing.')
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale,cs.forward)!=(d.scale,d.forward):raise ValueError('Restore the units and forward axis used to load patrols.')
    base=decode(d.baseline);rows=[];seen=set()
    actual=[o for o in d.collection.all_objects if ROW in o] if d.collection else []
    if len({o[ROW] for o in actual})!=len(actual):raise ValueError('Duplicate waypoint identity. Use Add Waypoint to extend a patrol.')
    for p in d.rows:
        ts=[]
        for t in p.transitions:
            waypoints=[]
            for w in t.waypoints:
                ob=w.object
                if ob is None:continue # Deleting a handle removes its route point; undo restores it.
                if (ob.type!='EMPTY' or ob.parent or ob.library or ob.override_library or ob.constraints or ob.animation_data
                        or ob.get(ROW)!=w.uid or ob not in actual):raise ValueError('Use local, unparented patrol waypoint empties.')
                if any(abs(v-1)>1e-5 for v in ob.scale) or any(abs(v)>1e-5 for v in ob.rotation_euler):
                    raise ValueError('Patrol waypoints support translation only.')
                seen.add(w.uid);position=world(context,ob.location if w.frame!=-1 else ob.matrix_basis.translation)
                old=next((x for op in base.rows for ot in op.transitions for x in ot.waypoints if x.uid==w.uid),None)
                if old and all(abs(a-b)<1e-5 for a,b in zip(position,old.position)):position=old.position
                waypoints.append(tags.Waypoint(w.uid,position,w.frame,w.bsp,w.sector_bsp,w.sector))
            ts.append(tags.Transition(t.uid,t.start,t.end,tuple(waypoints)))
        rows.append(tags.Patrol(p.uid,p.name,tuple(m.name for m in p.squads),
            tuple(tags.Destination(q.uid,q.objective,*(getattr(q,n) for n in tags.TIMES)) for q in p.points),tuple(ts),p.folder))
    if any(o[ROW] not in seen for o in actual):raise ValueError('Untracked patrol handle. Undo its duplication or reload patrols.')
    return replace(base,rows=tuple(rows),frames=working_frames(d))


def live_edit(context,d):
    context.view_layer.update()
    before=_saved.get(key(context.scene,d),decode(d.baseline))
    after=snapshot(context,d)
    edit=tags.Edit(before,after);tags.validate(edit,before)
    return edit


def edit_for(context,path,root):
    d=draft_for(context.scene)
    if not d or not d.baseline or (d.source,d.tags_root)!=(str(path),str(root)):return None
    e=live_edit(context,d)
    return e if tags.values(e.before, framed=True)!=tags.values(e.after, framed=True) else None


def accept_saved(scene,result):
    if result is None:return lambda:None
    d=draft_for(scene);old=d.baseline;old_layout=d.frame_layout;cached=_saved.get(key(scene,d))
    reference_changes=[];old_choices={name:tuple(r.name for r in getattr(d,name+'_choices')) for name in ('squads','objectives')}
    # Other editors can rename/remap the targets during this same save. Keep
    # the visible assignments tied to their acknowledged native identity.
    for p,saved in zip(d.rows,result.catalog.rows):
        if p.uid!=saved.uid:continue
        for member,name in zip(p.squads,saved.squads):reference_changes.append((member,'name',member.name));member.name=name
        for point,entry in zip(p.points,saved.points):reference_changes.append((point,'objective',point.objective));point.objective=entry.objective
        for t, saved_t in zip(p.transitions, saved.transitions):
            if t.uid != saved_t.uid:
                continue
            saved_rows = {w.uid:w for w in saved_t.waypoints}
            for waypoint in t.waypoints:
                if entry := saved_rows.get(waypoint.uid):
                    for field in ('frame','bsp','sector_bsp','sector'):
                        reference_changes.append((waypoint,field,getattr(waypoint,field)))
                        setattr(waypoint,field,getattr(entry,field))
    d.baseline=tags.encode(result.catalog);d.frame_layout='';_saved[key(scene,d)]=result.catalog
    for name in ('squads','objectives'):
        choices=getattr(d,name+'_choices');choices.clear()
        for label in getattr(result.catalog,name):choices.add().name=label
    def rollback():
        d.baseline=old
        d.frame_layout=old_layout
        for row,field,value in reference_changes:setattr(row,field,value)
        for name,labels in old_choices.items():
            choices=getattr(d,name+'_choices');choices.clear()
            for label in labels:choices.add().name=label
        if cached is None:_saved.pop(key(scene,d),None)
        else:_saved[key(scene,d)]=cached
    return rollback


def handle(context,d,w,name='Patrol Waypoint'):
    ob=bpy.data.objects.new(name,None);d.collection.objects.link(ob)
    ob[ROW]=w.uid;ob.location=CoordinateSystem.from_scene(context.scene.nwo).position(w.position,world_units=True)
    ob.empty_display_type='SPHERE';ob.empty_display_size=CoordinateSystem.from_scene(context.scene.nwo).distance(.12,world_units=True)
    ob.lock_rotation=(True,True,True);ob.lock_scale=(True,True,True)
    ob.nwo.export_this=False;ob.hide_render=True
    if w.frame!=-1:
        ob.hide_select=True
        ob.hide_viewport=True
    return ob


def write(context,d,cat):
    global _loading
    _loading=True
    try:
        for ob in list(d.collection.objects):
            if ROW in ob:bpy.data.objects.remove(ob,do_unlink=True)
        d.rows.clear()
        for p in cat.rows:
            r=d.rows.add();r.uid=p.uid;r.name=p.name;r.folder=p.folder
            for name in p.squads:r.squads.add().name=name
            for point in p.points:
                row=r.points.add()
                for k,v in asdict(point).items():setattr(row,k,v)
            for ti,t in enumerate(p.transitions):
                row=r.transitions.add();row.uid=t.uid;row.start=t.start;row.end=t.end
                for wi,w in enumerate(t.waypoints):
                    item=row.waypoints.add()
                    for k in ('uid','frame','bsp','sector_bsp','sector'):setattr(item,k,getattr(w,k))
                    item.object=handle(context,d,w,f'{p.name} · {ti+1}.{wi+1}')
        for name in ('squads','objectives'):
            target=getattr(d,name+'_choices');target.clear()
            for label in getattr(cat,name):target.add().name=label
    finally:_loading=False
    changed(context=context)


def load(context,path,root,*,reload=False,discard=False):
    d=draft_for(context.scene)
    if d.baseline and (d.source,d.tags_root)==(str(path),str(root)) and not reload:
        # Drafts saved before frame preview kept local coordinates on visible
        # empties. Upgrade their display without replacing any edited rows.
        before = decode(d.baseline)
        if not before.frames and any(w.frame >= 0 for p in d.rows for t in p.transitions for w in t.waypoints):
            actual = tags.read(path, root)
            if actual.revision == before.revision:
                d.baseline = tags.encode(replace(before, frames=actual.frames))
            for p in d.rows:
                for t in p.transitions:
                    for w in t.waypoints:
                        if w.frame >= 0 and w.object is not None:
                            w.object.hide_viewport = True
        return
    if d.baseline and not discard and edit_for(context,d.source,d.tags_root):raise ValueError('Save patrol edits before loading another scenario.')
    cat=tags.read(path,root)
    if not d.collection:
        d.collection=bpy.data.collections.new('AI Patrols');context.scene.collection.children.link(d.collection);d.collection[COLLECTION]=True
    d.source,d.tags_root,d.baseline=str(path),str(root),tags.encode(cat)
    d.frame_layout=''
    cs=CoordinateSystem.from_scene(context.scene.nwo);d.scale,d.forward=cs.scale,cs.forward
    _saved[key(context.scene,d)]=cat;write(context,d,cat);d.index=0
    workspaces._visibility.clear()


def protects(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or (not reload and (d.source,d.tags_root)==(str(path),str(root))):return False
    try:return bool(edit_for(context,d.source,d.tags_root))
    except (ValueError,RuntimeError):return True


def refresh_choices(context,d):
    global _loading
    from . import ai_authoring
    base=_saved.get(key(context.scene,d),decode(d.baseline))
    names={'squads':base.squads,'objectives':base.objectives}
    ai=getattr(context.scene,'nwo_ai_authoring',None)
    if ai and ai.source==d.source and ai.data:names['squads']=tuple(s['fields']['name'] for s in ai_authoring.snapshot(context)['squads'])
    objectives=getattr(context.scene,'nwo_objective_draft',None)
    if objectives and objectives.source==d.source:names['objectives']=tuple(o.name for o in objectives.objectives if not o.deleted)
    _loading=True
    try:
        for name,labels in names.items():
            choices=getattr(d,name+'_choices');choices.clear()
            for label in labels:choices.add().name=label
    finally:_loading=False


def reset(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or (not reload and (d.source,d.tags_root)==(str(path),str(root))):return
    _saved.pop(key(context.scene,d),None)
    if d.collection:
        for ob in list(d.collection.all_objects):
            if ROW in ob:bpy.data.objects.remove(ob,do_unlink=True)
    d.rows.clear();d.baseline='';d.frame_layout=''


class NWO_PatrolName(bpy.types.PropertyGroup):
    name:bpy.props.StringProperty(update=changed)


class NWO_PatrolWaypoint(bpy.types.PropertyGroup):
    uid:bpy.props.StringProperty()
    object:bpy.props.PointerProperty(type=bpy.types.Object)
    frame:bpy.props.IntProperty(default=-1)
    bsp:bpy.props.IntProperty(default=-1)
    sector_bsp:bpy.props.IntProperty(default=-1)
    sector:bpy.props.IntProperty(default=-1)


class NWO_PatrolDestination(bpy.types.PropertyGroup):
    uid:bpy.props.StringProperty()
    objective:bpy.props.StringProperty(name='Objective',update=changed)
    hold:bpy.props.FloatProperty(name='Hold',description='Seconds to hold after the squad reaches this objective',min=0,unit='TIME',update=changed)
    search:bpy.props.FloatProperty(name='Search',description='Seconds spent searching at this destination',min=0,unit='TIME',update=changed)
    pause:bpy.props.FloatProperty(name='Pause',description='Seconds to pause before choosing the next destination',min=0,unit='TIME',update=changed)
    cooldown:bpy.props.FloatProperty(name='Cooldown',description='Seconds before this destination can be selected again',min=0,unit='TIME',update=changed)


class NWO_PatrolTransition(bpy.types.PropertyGroup):
    uid:bpy.props.StringProperty()
    start:bpy.props.StringProperty(update=changed)
    end:bpy.props.StringProperty(update=changed)
    waypoints:bpy.props.CollectionProperty(type=NWO_PatrolWaypoint)
    waypoint_index:bpy.props.IntProperty()


class NWO_Patrol(bpy.types.PropertyGroup):
    uid:bpy.props.StringProperty()
    name:bpy.props.StringProperty(name='Name',update=changed)
    folder:bpy.props.IntProperty(default=-1)
    squads:bpy.props.CollectionProperty(type=NWO_PatrolName)
    squad_index:bpy.props.IntProperty()
    points:bpy.props.CollectionProperty(type=NWO_PatrolDestination)
    point_index:bpy.props.IntProperty()
    transitions:bpy.props.CollectionProperty(type=NWO_PatrolTransition)
    transition_index:bpy.props.IntProperty()


class NWO_PatrolDraft(bpy.types.PropertyGroup):
    source:bpy.props.StringProperty()
    tags_root:bpy.props.StringProperty()
    baseline:bpy.props.StringProperty()
    frame_layout:bpy.props.StringProperty()
    scale:bpy.props.StringProperty()
    forward:bpy.props.StringProperty()
    collection:bpy.props.PointerProperty(type=bpy.types.Collection)
    rows:bpy.props.CollectionProperty(type=NWO_Patrol)
    index:bpy.props.IntProperty()
    squads_choices:bpy.props.CollectionProperty(type=NWO_PatrolName)
    objectives_choices:bpy.props.CollectionProperty(type=NWO_PatrolName)
    show_routes:bpy.props.BoolProperty(name='Show Routes',default=True)


def destination_items(self,context):
    from .ai_authoring import enum_items
    p=selected(draft_for(context.scene))
    return enum_items([(q.uid,q.objective or 'Unassigned','') for q in p.points]) if p else []


class NWO_OT_PatrolEdit(bpy.types.Operator):
    bl_idname='nwo.patrol_edit'
    bl_label='Edit AI Patrol'
    bl_options={'REGISTER','UNDO'}
    action:bpy.props.StringProperty(options={'SKIP_SAVE'})
    start:bpy.props.EnumProperty(name='From',items=destination_items)
    end:bpy.props.EnumProperty(name='To',items=destination_items)
    def invoke(self,context,event):
        if self.action in ('ADD_TRANSITION','EDIT_TRANSITION'):
            p=selected(draft_for(context.scene));t=transition(p)
            if self.action=='EDIT_TRANSITION' and t:self.start,self.end=t.start,t.end
            elif p and len(p.points)>1:self.start,self.end=p.points[0].uid,p.points[1].uid
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)
    def draw(self,context):self.layout.prop(self,'start');self.layout.prop(self,'end')
    def execute(self,context):
        try:
            d=draft_for(context.scene);p=selected(d);t=transition(p)
            if self.action in ('REFRESH','ADD_SQUAD','ADD_POINT'):refresh_choices(context,d)
            if self.action=='LOAD':
                from . import objectives
                state=objectives.browser(context)
                if state is None:raise ValueError('Open a scenario workspace first.')
                load(context,Path(state.source),Path(state.tags_root));return {'FINISHED'}
            if self.action=='ADD':
                names={r.name for r in d.rows};i=1
                while f'patrol_{i}' in names:i+=1
                p=d.rows.add();p.uid=token();p.name=f'patrol_{i}';d.index=len(d.rows)-1
            elif self.action=='DUPLICATE':
                current=snapshot(context,d);old=current.rows[d.index];ids={x.uid:token() for x in (*old.points,*old.transitions,*(w for t in old.transitions for w in t.waypoints))}
                name=old.name+'_copy';i=2
                while any(r.name==name for r in current.rows):name=old.name+f'_copy_{i}';i+=1
                # A squad belongs to one patrol. Duplicates start unassigned.
                row=replace(old,uid=token(),name=name,squads=(),points=tuple(replace(q,uid=ids[q.uid]) for q in old.points),
                    transitions=tuple(replace(t,uid=ids[t.uid],start=ids[t.start],end=ids[t.end],waypoints=tuple(replace(w,uid=ids[w.uid]) for w in t.waypoints)) for t in old.transitions))
                write(context,d,replace(current,rows=(*current.rows,row)));d.index=len(d.rows)-1
            elif self.action=='REFRESH':pass
            elif not p:raise ValueError('Select a patrol first.')
            elif self.action=='DELETE':
                for tr in p.transitions:
                    for w in tr.waypoints:
                        if w.object:bpy.data.objects.remove(w.object,do_unlink=True)
                d.rows.remove(d.index);d.index=max(0,d.index-1)
            elif self.action=='ADD_SQUAD':p.squads.add();p.squad_index=len(p.squads)-1
            elif self.action=='REMOVE_SQUAD' and 0<=p.squad_index<len(p.squads):p.squads.remove(p.squad_index)
            elif self.action=='ADD_POINT':p.points.add().uid=token();p.point_index=len(p.points)-1
            elif self.action=='REMOVE_POINT' and 0<=p.point_index<len(p.points):
                uid=p.points[p.point_index].uid
                if any(uid in (tr.start,tr.end) for tr in p.transitions):raise ValueError('Remove transitions using this destination first.')
                p.points.remove(p.point_index)
            elif self.action in ('ADD_TRANSITION','EDIT_TRANSITION'):
                if self.start==self.end:raise ValueError('Choose two different destinations.')
                if any({x.start,x.end}=={self.start,self.end} and not (self.action=='EDIT_TRANSITION' and x==t) for x in p.transitions):raise ValueError('These destinations are already connected.')
                if self.action=='ADD_TRANSITION':t=p.transitions.add();t.uid=token();p.transition_index=len(p.transitions)-1
                if not t:raise ValueError('Select a transition first.')
                t.start=self.start;t.end=self.end
            elif self.action=='REMOVE_TRANSITION' and t:
                for w in t.waypoints:
                    if w.object:bpy.data.objects.remove(w.object,do_unlink=True)
                p.transitions.remove(p.transition_index)
            elif self.action in {'ADD_WAYPOINT', 'INSERT_WAYPOINT'}:
                if t is None:raise ValueError('Choose a transition before placing a waypoint.')
                if len(t.waypoints)>=10:raise ValueError('Reach supports 10 waypoints per transition.')
                last = len(t.waypoints)
                index = last
                if self.action == 'INSERT_WAYPOINT' and 0 <= t.waypoint_index < last:
                    index = t.waypoint_index + 1
                w = tags.Waypoint(token(), world(context, context.scene.cursor.location))
                ob = handle(context, d, w, f'{p.name} · Waypoint')
                row = t.waypoints.add()
                row.uid, row.object = w.uid, ob
                if index != last:
                    t.waypoints.move(last, index)
                t.waypoint_index = index
                context.view_layer.update()
                if ob.visible_get(view_layer=context.view_layer):
                    for other in context.selected_objects:other.select_set(False)
                    ob.select_set(True);context.view_layer.objects.active=ob
            elif self.action=='REMOVE_WAYPOINT' and t and 0<=t.waypoint_index<len(t.waypoints):
                w=t.waypoints[t.waypoint_index]
                if w.object:bpy.data.objects.remove(w.object,do_unlink=True)
                t.waypoints.remove(t.waypoint_index)
            elif self.action in ('UP','DOWN') and t:
                a=t.waypoint_index;b=a+(-1 if self.action=='UP' else 1)
                if 0<=a<len(t.waypoints) and 0<=b<len(t.waypoints):t.waypoints.move(a,b);t.waypoint_index=b
            elif self.action=='SELECT' and t and 0<=t.waypoint_index<len(t.waypoints):
                ob=t.waypoints[t.waypoint_index].object
                if ob:
                    for other in context.selected_objects:other.select_set(False)
                    ob.select_set(True);context.view_layer.objects.active=ob
            elif self.action in ('ENABLE','DISABLE','PLACE'):
                from .ai_authoring import live_controller
                c=live_controller(context)
                if not c:raise ValueError('Start Reach Sapien Live View first.')
                c.patrols.action=(self.action,p.uid)
            changed(context=context);return {'FINISHED'}
        except (ValueError,RuntimeError,OSError,IndexError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}


def route_frames(context, draft, patrol, *, defer=False):
    from .. import game_view
    from . import objectives

    if not draft.collection:
        return {}
    view = game_view._live
    if view is not None and view.scene == context.scene:
        controller = getattr(view, 'sapien_sync', None)
        if controller and view.window == context.window and not (view.suspended or controller.failed or controller.closed):
            return controller.patrols.route_frames(draft, patrol)
        return {}

    indices = {w.frame for transition in patrol.transitions for w in transition.waypoints if w.object and w.frame >= 0}
    if not indices:
        return {}
    table = working_frames(draft)
    bindings = {index: table[index] for index in sorted(indices) if index < len(table)}
    if not bindings:
        return {}
    projection = objectives.saved_projection(context, draft, draft_for, tuple(bindings.items()), bindings.values, defer=defer)
    if not projection:
        return {}
    poses = projection[1]
    return {index: poses[frame] for index, frame in bindings.items() if frame in poses}


def waypoint_position(context, waypoint, frames, coordinates):
    ob = waypoint.object
    if ob is None:
        return None
    if waypoint.frame == -1:
        # Patrol handles are unparented. Their authored transform is also
        # available before a newly detached or hidden handle is evaluated.
        return ob.matrix_basis.translation.copy()
    frame = frames.get(waypoint.frame)
    if frame is not None:
        position = frame.point(world(context, ob.location), to_world=True)
        return coordinates.position(position, world_units=True)


def destination_positions(context, draft, names, coordinates):
    from . import navigation, objectives

    state = objectives.browser(context)
    if not state or state.source != draft.source:
        return []
    catalog = objectives.navigation_catalog(state)
    objective_draft = context.scene.nwo_objective_draft
    keys = {(a.zone, a.area) for obj in objective_draft.objectives if not obj.deleted and obj.name in names
            for task in obj.tasks if not task.deleted for a in task.areas}
    areas = [catalog.areas[k] for k in keys if k in catalog.areas]
    projection = objectives.reference_projection(context, objectives.reference_overlay(context))
    if projection:
        areas.extend(navigation.projected_areas(tuple(areas), projection[1]))
    return [coordinates.position(point, world_units=True) for area in areas
            for point in (*area.outline, *area.firing_points)]


class NWO_OT_FramePatrol(bpy.types.Operator):
    bl_idname = 'nwo.frame_patrol'
    bl_label = 'Frame Patrol'
    bl_description = 'Fit the editor viewport to the available patrol geometry'
    bl_options = {'INTERNAL'}

    scope: bpy.props.EnumProperty(items=(
        ('PATROL', 'Patrol', 'All objective destinations and transition waypoints'),
        ('DESTINATION', 'Destination', 'The selected objective’s areas and firing points'),
        ('WAYPOINT', 'Waypoint', 'The current world position of the selected waypoint'),
    ))

    @classmethod
    def poll(cls, context):
        from .. import game_view, game_view_play
        draft = draft_for(context.scene)
        if not (draft and draft.baseline and selected(draft) and context.screen
                and any(area.type == 'VIEW_3D' for area in context.screen.areas)):
            return False
        view = game_view._live
        if view and view.scene == context.scene and (view.camera_source != 'BLENDER' or game_view_play.active(view)):
            cls.poll_message_set('Switch to Editor View to frame a patrol.')
            return False
        return True

    def execute(self, context):
        from . import objectives

        draft = draft_for(context.scene)
        patrol = selected(draft)
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        targets = []
        if self.scope != 'WAYPOINT':
            if self.scope == 'PATROL':
                destinations = patrol.points
            elif 0 <= patrol.point_index < len(patrol.points):
                destinations = (patrol.points[patrol.point_index],)
            else:
                destinations = ()
            targets = destination_positions(context, draft, {p.objective for p in destinations if p.objective}, coordinates)
        if self.scope != 'DESTINATION':
            frames = route_frames(context, draft, patrol)
            if self.scope == 'PATROL':
                waypoints = (w for t in patrol.transitions for w in t.waypoints)
            else:
                waypoint = selected_waypoint(draft)
                waypoints = (waypoint,) if waypoint is not None else ()
            for waypoint in waypoints:
                position = waypoint_position(context, waypoint, frames, coordinates)
                if position is not None:
                    targets.append(position)
        if not objectives.frame_points(context.screen, targets, coordinates.distance(2., world_units=True)):
            if self.scope == 'DESTINATION':
                message = 'This destination has no available objective areas or firing points.'
            elif self.scope == 'WAYPOINT' and waypoint is not None and waypoint.frame >= 0:
                from . import script_point_frames
                message = ('The saved pose for this waypoint’s anchor is unavailable.' if script_point_frames.offline(context)
                           else 'Enable Show Routes with the waypoint’s anchor active in Sapien Live View.')
            else:
                message = 'This patrol has no available geometry to frame.'
            self.report({'WARNING'}, message)
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_UL_PatrolRows(bpy.types.UIList):
    def draw_item(self,context,layout,data,item,icon,active_data,active_propname,index):
        if hasattr(item,'objective'):layout.label(text=item.objective or 'Choose an objective',icon='EMPTY_AXIS')
        elif hasattr(item,'start'):
            p=selected(draft_for(context.scene));names={q.uid:q.objective or 'Unassigned' for q in p.points}
            layout.label(text=f'{names.get(item.start,"?")} ↔ {names.get(item.end,"?")}',icon='CURVE_PATH')
        elif hasattr(item,'object'):layout.label(text=f'{index+1}: '+(item.object.name if item.object else 'Deleted'),icon='EMPTY_DATA')
        else:layout.label(text=item.name or 'Choose a squad',icon='GROUP')


class NWO_OT_RetryPatrolSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_patrol_sync'
    bl_label = 'Retry Patrol Sync'
    bl_description = 'Apply the current Blender patrol draft to Sapien again'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.authoring_busy:
            return False
        result = controller.readiness.features.get('patrols')
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT})

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).patrols.restore()
        return {'FINISHED'}


def buttons(layout,actions):
    r=layout.row(align=True)
    for action,label,icon in actions:r.operator('nwo.patrol_edit',text=label,icon=icon).action=action


class NWO_PT_Patrols(bpy.types.Panel):
    bl_label='Squad Patrols'
    bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Patrols'
    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='AI'
    def draw(self,context):
        l=self.layout;d=draft_for(context.scene)
        if not d.baseline:buttons(l,[('LOAD','Load Patrols','IMPORT')]);return
        l.template_list('NWO_UL_PatrolRows','patrols',d,'rows',d,'index',rows=3)
        buttons(l,[('ADD','','ADD'),('DUPLICATE','','DUPLICATE'),('DELETE','','REMOVE')])
        if NWO_OT_RetryPatrolSync.poll(context):
            l.operator('nwo.retry_patrol_sync', icon='FILE_REFRESH')
        p=selected(d)
        if not p:return
        l.prop(p,'name')
        row = l.row(align=True)
        row.prop(d, 'show_routes')
        row.operator('nwo.frame_patrol', text='Frame Patrol', icon='VIEWZOOM').scope = 'PATROL'
        buttons(l,[('REFRESH','Refresh Squad / Objective Choices','FILE_REFRESH')])
        box=l.box();box.label(text='Squads')
        box.template_list('NWO_UL_PatrolRows','members',p,'squads',p,'squad_index',rows=2)
        if 0<=p.squad_index<len(p.squads):box.prop_search(p.squads[p.squad_index],'name',d,'squads_choices',text='Squad')
        buttons(box,[('ADD_SQUAD','','ADD'),('REMOVE_SQUAD','','REMOVE')])
        box=l.box();box.label(text='Objective Destinations')
        box.template_list('NWO_UL_PatrolRows','points',p,'points',p,'point_index',rows=3)
        buttons(box,[('ADD_POINT','','ADD'),('REMOVE_POINT','','REMOVE')])
        if 0<=p.point_index<len(p.points):
            q=p.points[p.point_index]
            row = box.row(align=True)
            row.prop_search(q,'objective',d,'objectives_choices',text='Objective')
            row.operator('nwo.frame_patrol', text='', icon='VIEWZOOM').scope = 'DESTINATION'
            grid=box.grid_flow(columns=2,even_columns=True)
            for n in tags.TIMES:grid.prop(q,n)
        box=l.box();box.label(text='Transitions')
        box.template_list('NWO_UL_PatrolRows','transitions',p,'transitions',p,'transition_index',rows=3)
        buttons(box,[('ADD_TRANSITION','','ADD'),('REMOVE_TRANSITION','','REMOVE'),('EDIT_TRANSITION','Endpoints','GREASEPENCIL')]);t=transition(p)
        if t:
            box.template_list('NWO_UL_PatrolRows','waypoints',t,'waypoints',t,'waypoint_index',rows=3)
            attached = 0 <= t.waypoint_index < len(t.waypoints) and t.waypoints[t.waypoint_index].frame >= 0
            actions = [('INSERT_WAYPOINT','Insert at Cursor','ADD'),('REMOVE_WAYPOINT','','REMOVE'),('UP','','TRIA_UP'),('DOWN','','TRIA_DOWN')]
            if not attached:
                actions.append(('SELECT','','RESTRICT_SELECT_OFF'))
            row = box.row(align=True)
            buttons(row, actions)
            if selected_waypoint(d):
                row.operator('nwo.frame_patrol', text='', icon='VIEWZOOM').scope = 'WAYPOINT'
            if attached:
                box.label(text='Frame-attached waypoint', icon='LINKED')
            from .patrol_waypoint_frames import NWO_OT_PatrolWaypointFrame
            if NWO_OT_PatrolWaypointFrame.poll(context):
                frames = box.row(align=True)
                frames.operator('nwo.edit_patrol_waypoint_frame', text='Set Frame', icon='LINKED')
                if attached:
                    frames.operator('nwo.edit_patrol_waypoint_frame', text='Detach', icon='UNLINKED').detach = True
                    frames.operator('nwo.edit_patrol_waypoint_frame', text='Move to Cursor').keep_frame = True
        buttons(l,[('PLACE','Place Squads','PLAY'),('ENABLE','Enable','CHECKMARK'),('DISABLE','Disable','PAUSE')])
        from .ai_authoring import live_controller
        c=live_controller(context)
        if c and c.patrols.error:
            from textwrap import wrap
            for line in wrap(c.patrols.error,42):l.label(text=line)


def route_geometry(context, patrol, centers, frames, coordinates):
    names = {q.uid: q.objective for q in patrol.points}
    segments, handles = [], []
    radius = coordinates.distance(.12, world_units=True)
    for transition in patrol.transitions:
        points = [centers.get(names.get(transition.start))]
        for waypoint in transition.waypoints:
            if waypoint.object is None:
                continue
            center = waypoint_position(context, waypoint, frames, coordinates)
            points.append(center)
            if waypoint.frame != -1 and center is not None:
                for axis in range(3):
                    a, b = center.copy(), center.copy()
                    a[axis] -= radius
                    b[axis] += radius
                    handles.extend((a, b))
        points.append(centers.get(names.get(transition.end)))
        for a, b in zip(points, points[1:]):
            if a is not None and b is not None:
                segments.extend((a, b))
    return tuple(tuple(point) for point in segments), tuple(tuple(point) for point in handles)


def draw_routes():
    global _centers, _overlay, _area_overlay
    context=bpy.context
    if workspaces.mode(context.workspace)!='AI' or not context.space_data.overlay.show_overlays:return
    d=draft_for(context.scene);p=selected(d)
    if not d.show_routes or not p or not workspaces.editing_source(context.workspace, d.source):return
    from . import objectives
    state=objectives.browser(context);cat=objectives.navigation_catalog(state) if state else None
    centers={};cs=CoordinateSystem.from_scene(context.scene.nwo)
    if cat:
        preview_key=(id(cat),cs,tuple(q.objective for q in p.points))
        if _centers[0]!=preview_key:
            for obj in cat.objectives:
                if obj.name not in preview_key[2]:continue
                keys={link.key for task in obj.tasks for link in task.areas}
                coords=[point for key in keys if key in cat.areas for point in (cat.areas[key].firing_points or cat.areas[key].outline)]
                if coords:centers[obj.name]=cs.position(tuple(sum(v[i] for v in coords)/len(coords) for i in range(3)),world_units=True)
            _centers=(preview_key,centers)
        centers=_centers[1]
        from .objective_overlay import Overlay,line_vertices,AREA_COLOUR,POINT_COLOUR
        if _area_overlay is None:_area_overlay=Overlay()
        name=p.points[p.point_index].objective if 0<=p.point_index<len(p.points) else ''
        areas={link.key for obj in cat.objectives if obj.name==name for task in obj.tasks for link in task.areas}
        _area_overlay.draw_geometry((id(cat),cs,name),lambda:line_vertices([cat.areas[k] for k in areas if k in cat.areas],cs),
                                    (True,True),(AREA_COLOUR,POINT_COLOUR),(2.,1.5),xray=False)
    frames = route_frames(context, d, p, defer=True)
    geometry = route_geometry(context, p, centers, frames, cs)
    if not any(geometry):return
    from .objective_overlay import Overlay
    if _overlay is None:_overlay=Overlay()
    _overlay.draw_geometry(geometry,lambda:geometry,(True,True),((.1,.8,1.,1.),(.92,.72,.26,1.)),(2.,1.5),xray=False)


from .patrol_waypoint_frames import NWO_OT_PatrolWaypointFrame

classes=(NWO_PatrolName,NWO_PatrolWaypoint,NWO_PatrolDestination,NWO_PatrolTransition,NWO_Patrol,NWO_PatrolDraft,
         NWO_OT_PatrolEdit,NWO_OT_FramePatrol,NWO_OT_RetryPatrolSync,NWO_OT_PatrolWaypointFrame,NWO_UL_PatrolRows,NWO_PT_Patrols)
@persistent
def clear_cache(_):
    global _centers
    from . import saved_floor
    saved_floor.close()
    _saved.clear();decode.cache_clear();_centers=(None,{})
    for overlay in (_overlay,_area_overlay):
        if overlay:overlay.clear()


def register():
    global _draw
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_patrol_draft=bpy.props.PointerProperty(type=NWO_PatrolDraft)
    bpy.app.handlers.load_post.append(clear_cache)
    if not bpy.app.background:_draw=bpy.types.SpaceView3D.draw_handler_add(draw_routes,(),'WINDOW','POST_VIEW')
def unregister():
    global _draw, _overlay, _area_overlay, _centers
    from . import saved_floor
    saved_floor.close()
    if _draw:bpy.types.SpaceView3D.draw_handler_remove(_draw,'WINDOW');_draw=None
    if clear_cache in bpy.app.handlers.load_post:bpy.app.handlers.load_post.remove(clear_cache)
    del bpy.types.Scene.nwo_patrol_draft
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
    _saved.clear();decode.cache_clear()
    _overlay=_area_overlay=None;_centers=(None,{})
